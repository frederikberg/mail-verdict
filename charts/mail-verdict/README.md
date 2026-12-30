# MailVerdict Helm Chart

Installs [MailVerdict](https://github.com/frederikberg/mail-verdict) and its keeper, the small
service that holds people's unlocked keys. What the whole protects, how to back it up and how to
get it back is [docs/operating.md](../../docs/operating.md); read its first section before you
invite anybody.

## Installing

Three pieces in **one namespace**, `mail` here: a PostgreSQL database, PostIMAP by
[its own chart](https://github.com/frederikberg/postimap/tree/main/charts/postimap), and this chart.
The files in [`examples/`](examples/) fit together as they are, for
[CloudNativePG](https://cloudnative-pg.io/) and Traefik.

**1. The database.** Replace the passwords and the instance key in
[`cnpg-cluster.yaml`](examples/cnpg-cluster.yaml), and store the instance key somewhere outside the
cluster too. On a single node set `instances: 1`.

```bash
kubectl create namespace mail
kubectl apply -n mail -f cnpg-cluster.yaml
kubectl wait -n mail --for=condition=Ready cluster/mail-postgres --timeout=10m
```

Any PostgreSQL 18 without extensions does. What it needs is in that file: a database owned by
PostIMAP's role, the role `postimap_app`, and a role for MailVerdict that is a member of it, may
connect to the database and may create tables in its schema.

**2. PostIMAP**, 2.0.0 or newer:

```bash
helm install postimap oci://ghcr.io/frederikberg/charts/postimap --version 2.0.0 \
  -n mail -f postimap-values.yaml
```

**3. MailVerdict**, after setting the sign-in service under `config.auth` and your host name in
[`values-production.yaml`](examples/values-production.yaml):

```bash
helm install mail-verdict oci://ghcr.io/frederikberg/charts/mail-verdict --version <version> \
  -n mail -f values-production.yaml --wait
```

For the phone apps, also set `config.auth.native_client_id`: [Phone apps](../../docs/operating.md#phone-apps).

**4. The way in.** [`traefik-access.yaml`](examples/traefik-access.yaml) has the two Traefik objects
the values refer to; the sign-in proxy itself is installed with its own chart, and the certificate for
your host name goes into the Secret `mail-verdict-tls`. What any proxy in
front has to get right: [The sign-in in front](../../docs/operating.md#the-sign-in-in-front).

The order of 2 and 3 does not matter: each waits for the other.

**5. Backups.** [`cnpg-backup.yaml`](examples/cnpg-backup.yaml) sends the database to an object
store, [`cnpg-restore.yaml`](examples/cnpg-restore.yaml) brings it back. What else to keep:
[Backing up](../../docs/operating.md#backing-up).

## The keeper

- **Three copies**, spread over the nodes, hand their keys to each other. While one runs, nobody is
  locked. On a single node three still let a keeper release pass unnoticed; after a reboot of that
  node everybody is locked until one of their devices unlocks.
- **A release of the app does not restart it.** It has its own version, `keeper.image.tag`, and its
  pod carries nothing of the app's. What does replace the copies, one after the other: another
  `keeper.*` value, or another release or chart name.
- **It gives keys to a pod only if that is the pod the chart made**: same image, command, variables,
  mounts and volumes, no additional container. Both charts publish what their pod looks like in a
  ConfigMap, `<fullname>-shapes` here and `<fullname>-shape` of PostIMAP's, which `keeper.syncShape`
  names. A service mesh or an admission webhook that adds something to these pods makes the keeper
  refuse them; its log names the field. [keeper/docs/kubernetes.md](../../keeper/docs/kubernetes.md)
  explains the check and its limits.
- **Nobody needs to get into its pods.** A process started there makes that copy exit and forget
  everything. Read its log instead, and give `pods/exec` in this namespace to nobody who does not
  need it.
- It alone may ask the API server something: reviewing tokens, reading a pod of its namespace and the
  two ConfigMaps. The app and PostIMAP get no access to the API.

A node drain moves its copy to another node at once, and a PodDisruptionBudget keeps a second one
from being evicted meanwhile. A drain that ignores budgets does not wait for that: check that all
copies are ready before the next node.

## TLS and network

- **The app's port speaks TLS, always.** Without `tls.secretName` the app makes itself a certificate
  at every start, and the ingress controller must be told to accept it: for Traefik the
  ServersTransport in `traefik-access.yaml`, for ingress-nginx the annotation
  `nginx.ingress.kubernetes.io/backend-protocol: HTTPS`. With a certificate from cert-manager the
  controller can check it; a renewal is taken over without a restart.
- **The database connection uses TLS** and fails without it. `databaseTls.caSecret` names the CA to
  check the server with; set it, or whoever takes the database's place is not noticed.
- **A NetworkPolicy** lets only the app, PostIMAP and the copies reach the keeper. List your ingress
  controller under `networkPolicy.ingressFrom` to close the app's port to the rest of the cluster.
  `networkPolicy.restrictEgress` limits what the app may reach; the comment in `values.yaml` lists
  what it needs.

  Policies add up: where another policy of yours already admits only the ingress controller, an empty
  `ingressFrom` opens the port to everybody again.

## The paths without a sign-in

With `ingress.enabled` the chart makes two Ingresses: one with `ingress.annotations`, where the
sign-in proxy goes, and one for exactly the paths of `ingress.publicPaths`. If you route by objects
of your own, copy that list. `/api/unlock` and `/api/unlock/transport` are how a person's devices
unlock the server in the background after everything was down; behind a sign-in they cannot.

`apiIngress` is a further Ingress for clients that bring their own token, on a host or path the
sign-in proxy does not cover.

## Secrets

One Secret, yours (`existingSecret`, with the key names of `existingSecretKeys`) or made by the chart
(`secret.create`, which puts the values into Helm's release history: for trying it out).

| Key (`existingSecretKeys.*`) | Default name | Required | Holds |
|---|---|---|---|
| `databaseUrl` | `MAIL_VERDICT_DATABASE_URL` | yes | `postgresql+asyncpg://mailverdict:<password>@<host>:5432/postimap` |
| `encryptionKey` | `ENCRYPTION_KEY` | yes | The instance key, 64 hex characters. What is lost without it: [Backing up](../../docs/operating.md#backing-up) |
| `anthropicApiKey`, `openaiApiKey` | `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` | no | Fallback for provider keys not entered in the app |

## Configuration

`config:` is a sparse override of
[`config/config.yaml`](../../config/config.yaml), whose comments are the documentation: set only what
you change. `config.auth` is the one section you have to fill in. A value that lives in a Secret goes
in through `extraEnv` as `MAIL_VERDICT_<SECTION>_<KEY>`; Kubernetes expands `$(NAME)` from variables
defined before it, so several can be joined into one comma-separated list:

```yaml
extraEnv:
  - name: WEB_CLIENT_ID
    valueFrom: {secretKeyRef: {name: oauth2-proxy-secrets, key: client-id}}
  - name: MAIL_VERDICT_AUTH_AUDIENCES
    value: "$(WEB_CLIENT_ID),<api audience>"
```

Every value of the chart, with its default and reason, is in [`values.yaml`](values.yaml).

## Why the app runs once

Live updates and the readers of the database's notifications live in one process, so a second replica
would show some people nothing new. `replicaCount` is pinned to `1` by the schema, and a release
stops the old pod before it starts the new one: the app is away for that moment, and nobody is
locked. Its volume holds people's search files. Give it a storage class whose volumes can follow the
pod to another node; a missing file is made again from the database.

## Probes

None of them runs a command in a container, and none depends on anybody being unlocked.

- **App, ready** (`/api/health`): the database answers and PostIMAP's contract version is the one this
  release knows.
- **App, alive** (`livenessPort`): a socket on a thread of its own, so that a busy app is not taken
  for a dead one.
- **Keeper, ready** (`/ready`): this copy holds what the others hold, which is what a rolling update
  waits for.

## Rendering from the registry

`helm template` and `helm pull` write `Pulled:` and `Digest:` lines to stdout when the chart is an
OCI address, so piping straight into `kubectl apply -f -` fails with `apiVersion not set, kind not
set`. Pull it first, into a folder that exists:

```bash
helm pull oci://ghcr.io/frederikberg/charts/mail-verdict --version <version> -d ./charts
helm template mail-verdict ./charts/mail-verdict-<version>.tgz -f values.yaml | kubectl apply -f -
```
