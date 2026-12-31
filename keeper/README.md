# MailVerdict keeper

Holds the unlocked keys of a MailVerdict install: in memory only, one copy per node, each handing
its keys to the others. An app release, a crash or the loss of a node therefore locks nobody,
while the disk, a backup and an ordinary look into a pod show no key. With all copies gone
everybody is locked until one of their devices unlocks; nothing is lost.

One way in does lie in the database: for a person the operator set up before they came (custody),
MailVerdict keeps it there, encrypted with its instance key. A backup made in that time opens with the instance key, also after custody has ended
([Backing up](../docs/operating.md#backing-up)).

It has its own dependencies, image and version, and is built from this folder alone: releasing
the app never replaces it.

- [docs/protocol.md](docs/protocol.md): every request, for whoever writes a client; recorded
  values in [vectors/](vectors/protocol.json)
- [docs/kubernetes.md](docs/kubernetes.md): who gets keys on Kubernetes, permissions, what a
  chart contains, running it
- `src/mail_verdict_keeper/server.py`: the service and its environment variables;
  `client.py`: what the app uses

## How it holds a key

- Person keys lie in one `memfd_secret` region, which neither `/proc/<pid>/mem`, a core dump nor
  swap contains; where the kernel has no `memfd_secret`, in locked pages left out of dumps. The
  start fails with a message when the locked-memory limit does not cover the region.
- The process allows no core dump, cannot be read by another process of its user, and refuses to
  start with the interpreter's remote debugging enabled.
- Keys leave only sealed to the caller's own key (HPKE, ML-KEM-768 with X25519), never merely
  over TLS.
- With `KEEPER_TRIPWIRE=on` the keeper exits when another process appears in its container.
- At every start it derives known ways in and compares them with pinned values; at every key
  change it seals to a throwaway way in and opens it again before anything is answered.

## Copies

Each person has a version in the database, a generation that only grows. A copy hands out a key
only under the version it holds it for and refuses anything older than the newest it has heard
of; copies pull what they lack from each other every few seconds and when nudged. There is no
vote, so the last copy standing keeps serving. `store.py` is the rule, `keeper.py` the hand-over.

## Without Kubernetes

`KEEPER_GATE=secrets` and a folder with one secret file per role (`keeper`, `app`, `sync`, at
least 32 characters each): the keeper mounts all three, the app and the sync service their own.
Whoever reads the `keeper` or `app` file and reaches a copy can ask it for every key it holds; the
`sync` file gets the keys of mail accounts.

```bash
docker run -e KEEPER_GATE=secrets -e KEEPER_SECRETS=/run/keeper -e KEEPER_COPIES=1 \
    -e KEEPER_PEERS= -v ./secrets:/run/keeper:ro ghcr.io/frederikberg/mail-verdict-keeper
```

The image runs as user 10001, who has to be able to read those files. A container health check that
runs a command inside the container trips the tripwire; use `GET /ready`. The repository's
[`compose.yaml`](../compose.yaml) runs two copies, makes the secrets and has the commands that replace
one copy after the other.

## Developing

```bash
uv venv --python 3.15 && uv pip install -e ".[server,dev]"
ruff check . && mypy
pytest tests/unit tests/copies     # no container; three copies run as processes
pytest tests/image                 # needs Docker: the image, its tripwire, a memory search
pytest tests/cluster               # needs Docker, kind and kubectl: a throwaway cluster
```

Dependencies are pinned in `uv.lock`, which the image installs. A change of `cryptography` is
safe when `tests/unit/test_vectors.py` passes: the recorded ways in, wrapped keys and tags still
open.

## Releasing

A tag `keeper-v<version>` matching `pyproject.toml` publishes the image. Copies of two releases
hand over to each other only while their requests are compatible: a copy that is not understood
stays not ready and the rolling update stops, with the old copies still serving.

The chart (`keeper.image.tag`) and `compose.yaml` name the version they run;
`scripts/check_release_versions.py` holds both to `pyproject.toml`.
