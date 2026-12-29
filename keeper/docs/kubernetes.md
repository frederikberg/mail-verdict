# The keeper on Kubernetes

Who gets keys there, what the keeper needs from the cluster, and what a chart has to contain.
The [MailVerdict chart](../../charts/mail-verdict/README.md) and PostIMAP's contain it;
[`tests/cluster/`](../tests/cluster/test_cluster.py) installs the same by hand into a throwaway
cluster to try what a chart never does.

## Who gets keys

For every request the keeper establishes three things (`kube.py`):

- **The token is a pod's.** The caller sends a service-account token whose audience is the
  keeper's. The keeper has the API server review it; the review names the service account, the
  pod and the pod's uid. A token for the API server's own audience is not accepted, and neither
  is one of another namespace.
- **The pod is the chart's.** The keeper reads the pod and compares it with the pod template the
  chart wrote for that service account's role (`shape.py` lists the compared fields): containers
  and init containers with image, command, arguments, working directory, environment (names,
  values and references), mounts, lifecycle hooks and exec probes; volumes with their type and
  source; debug containers; host network, host and shared process namespace; host aliases and
  DNS settings. A pod with one more container, another command, a proxy variable or another
  ConfigMap behind a volume is refused, and the keeper's log says which field differs.
- **Keys go to the pod's own address.** The request names a public key and a port. The keeper
  fetches the key the pod shows at `<pod IP>:<port>` and seals only if it is the same. Whoever
  uses a pod's token from somewhere else is therefore refused when naming a key of their own,
  and gets a message only the pod can open when naming the pod's.

A new way in needs the secret of an existing one in the same request, and a tag is made only
together with such a secret. So a token by itself yields nothing that opens anything. What it
does allow is refusal of service: naming a far higher generation for a person makes every copy
refuse the real one until all copies have restarted.

**When the API server gives no answer** (unreachable, failing, or refusing the keeper itself) a
caller checked before, with the same token, keeps passing; a caller never seen gets 503 and asks
another copy. A checked caller is asked about again every 30 seconds, and the moment the API
server says no (token invalid, pod gone, pod changed) it is forgotten. A copy that restarts while
the API server is away is still filled by the others, which know it; it cannot check callers
itself until the API server answers.

What this does not stop: a caller that can change traffic inside the cluster, or a chart's
ConfigMap of shapes. Replies carry no proof, so a false keeper behind the Service name would be
handed the next device secret; that is the same position as changing the traffic at the ingress.

## Permissions

The keeper's service account needs exactly:

| Kind | Rule |
|---|---|
| ClusterRole and ClusterRoleBinding | `create` on `tokenreviews` in `authentication.k8s.io` (token reviews are not namespaced) |
| Role and RoleBinding in its namespace | `get` on `pods` |
| same Role | `get` on `configmaps`, `resourceNames` limited to the shapes ConfigMaps |

Nobody else needs anything: the app and the sync service ask the API server for nothing.

## What the chart contains

- **A service account per role** (keeper, app, sync), since the service account decides the
  role. `automountServiceAccountToken: false` on all three pods.
- **The token for the keeper** in the app, sync and keeper pods: a projected
  `serviceAccountToken` volume with the keeper's `audience` and an explicit `expirationSeconds`.
- **API access for the keeper pod only**, as an explicit projected volume at
  `/var/run/secrets/kubernetes.io/serviceaccount` with `token`, `ca.crt` and `namespace`.
- **The shapes ConfigMaps**, one per chart, named in `KEEPER_SHAPES`, each with the key `shapes.json`:
  `{"<role>": {"serviceAccount": "...", "ports": [...], "pod": <pod spec>}}` for `keeper`, `app`
  and `sync`. `pod` is the same rendered pod template the workload uses, `ports` are the
  recipient ports of the role's processes (for `keeper` its service port). The keeper reads it
  through the API at every check, so a release that changes a pod template needs no keeper
  restart and has no delay.
  - Write compared fields the way the API server returns them: explicit `expirationSeconds`,
    quantities in canonical form. The cluster test compares a template with a real pod.
  - One that is missing leaves its roles unknown and the others as they are, so either service can
    be installed first. A role named by two of them stops the check for everybody not checked
    before: neither can take over the other's.
  - Whoever may change one of them decides who gets keys.
- **The keeper workload:** three replicas, spread over the nodes, `maxSurge: 0` and
  `maxUnavailable: 1`, readiness probe `GET /ready` (ready means filled, so a rolling update
  waits for the hand-over), no exec probe anywhere. Environment as in `server.py`'s usage text;
  `KEEPER_PEERS` is the headless Service's name and port.
- **A headless Service with `publishNotReadyAddresses: true`**: a copy being filled has to find
  the others, and they it.
- **Nothing in the keeper's pod template that changes with an app release** (no app version
  label, no checksum of shared configuration), or every release replaces the copies.
- **A NetworkPolicy** that lets only the app, sync and keeper pods reach the keeper's port, and
  only keeper pods reach the recipient ports. Every request from elsewhere costs the API server
  a token review.
- The pod runs as any non-root user with all capabilities dropped and a read-only root
  filesystem; the image needs nothing else. The keeper needs 128 kB of the locked-memory
  limit, which the kernel counts for all containers of one user id on a node together: a user
  id of its own keeps other pods from using it up.
- Recipient ports: one per process that asks for keys, set in that process's configuration and
  listed in `ports`.

## Running it

- **A shell in a keeper pod ends that copy** (`kubectl exec`, `kubectl debug` with a target, an
  exec probe): it logs one line, exits with status 70 and comes back empty, filled by the
  others. Doing that to all copies in a row locks everybody. Read its log instead.
- **After restoring the database from a backup, stop all keeper copies once, at the same time.** They
  remember the newest generation of every person, hand that to copies started beside them, and
  refuse the older ones of the restored rows.
- **A copy that another copy refuses stays not ready** and says so in its log every minute. A
  rolling update then stops with the old copies still serving, instead of ending with three
  empty ones.
- **A PodDisruptionBudget holds back an eviction, not a deletion.** Before draining the next node
  with a command that deletes pods, or restarting it, wait until all copies are ready again.
- All copies gone means everybody is locked until one of each person's devices unlocks; nothing
  is lost.
