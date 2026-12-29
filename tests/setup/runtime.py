"""
Container runtime bootstrap for the pg and e2e test layers.

Rootless podman does not populate DOCKER_HOST or run a ryuk-compatible
reaper the way a Docker daemon does. This module makes testcontainers work
against it without any per-developer shell setup, and fails loudly with the
exact fix command when no runtime is reachable at all -- a test layer that
needs containers must never silently skip for their absence.

Ryuk being disabled here is not a degraded version of cleanup -- it is none.
Ryuk's entire purpose is removing what a *killed* process leaves behind (a
foreground command hitting a timeout, an agent stopped, a machine-wide OOM);
a process that exits normally already tears its own containers down via its
fixtures' or scripts/devstack.py's own context managers, Ryuk or not. Without
it, a killed run's containers simply sit there forever, indistinguishable
from a legitimately long-running stack by anything that looks at their age --
so `owner_labels`/`sweep_orphaned_containers` below identify them by whether
the specific process that started them is still alive instead.
"""

from __future__ import annotations

import json
import os
import random
import re
import socket
import sys
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from testcontainers.core.container import DockerContainer

# How much of a service's log a failure shows (digest_log).
_RECENT_LINES = 6
_TROUBLES = 15
_LINE_LENGTH = 300

PODMAN_SOCKET_ENV = "XDG_RUNTIME_DIR"

# Every container this project's test/dev tooling starts carries these,
# applied via DockerContainer.with_kwargs(labels=owner_labels()) in
# tests/setup/containers.py -- never on compose.dev.yaml's containers,
# which podman compose creates directly rather than through this API, so
# the persistent dev stack can never carry them and can never be swept.
LABEL_ROLE = "mail-verdict.role"
LABEL_OWNER_PID = "mail-verdict.owner-pid"
LABEL_OWNER_FINGERPRINT = "mail-verdict.owner-fingerprint"
ROLE_TEST = "test"


class ContainerRuntimeError(Exception):
    """Raised when no usable container runtime is found."""


DOCKER_DEFAULT_SOCKET = Path("/var/run/docker.sock")


def bootstrap_container_runtime() -> None:
    """
    Ensure a container runtime is reachable before any testcontainers fixture starts,
    then sweep whatever a previous, now-dead process left behind.

    Three cases, in order:
      1. DOCKER_HOST already set -- an explicit setting (CI, a remote
         runtime) always wins, left untouched.
      2. The standard Docker socket exists (a real Docker daemon, or a
         DinD CI runner) -- testcontainers finds it on its own; nothing to
         set.
      3. Neither of the above: probe the rootless podman socket location
         and point testcontainers at it explicitly, since podman does not
         populate DOCKER_HOST itself.

    Raises:
        ContainerRuntimeError: If none of the three apply, with the exact
            command to fix it.
    """
    if os.environ.get("DOCKER_HOST"):
        _sweep_and_report()
        return

    if DOCKER_DEFAULT_SOCKET.exists():
        _sweep_and_report()
        return

    runtime_dir = os.environ.get(PODMAN_SOCKET_ENV)
    if runtime_dir:
        socket_path = Path(runtime_dir) / "podman" / "podman.sock"
        if socket_path.exists():
            os.environ["DOCKER_HOST"] = f"unix://{socket_path}"
            # Rootless podman has no ryuk-compatible reaper; container
            # cleanup falls back to testcontainers' own fixture teardown
            # (or scripts/devstack.py's own) and, for whatever that missed
            # because its owning process never got to run it, the sweep
            # below.
            os.environ.setdefault("TESTCONTAINERS_RYUK_DISABLED", "true")
            _sweep_and_report()
            return

    raise ContainerRuntimeError(
        "No container runtime found. This test layer requires one -- set "
        "DOCKER_HOST explicitly, or enable the rootless podman socket:\n\n"
        "    systemctl --user enable --now podman.socket\n"
    )


def _sweep_and_report() -> None:
    removed = sweep_orphaned_containers()
    if removed:
        print(
            f"Removed {len(removed)} container(s) orphaned by a dead process: "
            f"{', '.join(removed)}",
            file=sys.stderr,
        )


def process_fingerprint(pid: int) -> str | None:
    """
    A cheap fingerprint for whichever process currently holds `pid`, distinct
    from whatever the OS might later reuse that same PID for.

    `/proc/<pid>`'s own ctime marks when the kernel allocated that PID to the
    process presently holding it -- a later, unrelated process the OS hands
    the same PID to (PIDs wrap and get reused) gets a different one, so a
    fingerprint recorded at container-creation time that no longer matches
    means the original owner is provably gone, not just that the PID number
    happens to be free. None if nothing holds `pid` at all right now.
    """
    try:
        return str(os.stat(f"/proc/{pid}").st_ctime)
    except (FileNotFoundError, ProcessLookupError, NotADirectoryError, PermissionError):
        return None


def owner_labels() -> dict[str, str]:
    """
    Labels every container this process starts should carry.

    Keyed on this process's own fingerprint, not on when the container was
    created -- age is useless here, since a genuine orphan and a
    legitimately long-running development stack accumulate it identically.
    Whether the specific process that requested this container is still
    alive is the actual question, and the only one sweep_orphaned_containers
    asks.
    """
    pid = os.getpid()
    fingerprint = process_fingerprint(pid)
    assert fingerprint is not None, "a live process always has a /proc entry for its own pid"
    return {
        LABEL_ROLE: ROLE_TEST,
        LABEL_OWNER_PID: str(pid),
        LABEL_OWNER_FINGERPRINT: fingerprint,
    }


def sweep_orphaned_containers() -> list[str]:
    """
    Remove every container carrying this project's test-role label whose
    owning process is confirmed dead, and return the names of whatever was
    removed.

    "Confirmed dead" means process_fingerprint(owner_pid) no longer matches
    what was recorded at creation time -- never an age threshold, and never
    just "no PID with this number exists", since a reused PID with a
    mismatched fingerprint is exactly as dead as a missing one. A container
    whose owner labels are missing or unparseable (not one of ours, or from
    a version of this tooling that predates labelling) is left alone rather
    than guessed at.
    """
    from docker.errors import NotFound

    import docker

    client = docker.from_env()
    removed = []
    containers = client.containers.list(
        all=True, filters={"label": f"{LABEL_ROLE}={ROLE_TEST}"},
        # Another session's container may go between being listed and looked at.
        ignore_removed=True,
    )
    for container in containers:
        owner_pid = container.labels.get(LABEL_OWNER_PID)
        owner_fingerprint = container.labels.get(LABEL_OWNER_FINGERPRINT)
        if owner_pid is None or owner_fingerprint is None:
            continue
        try:
            pid = int(owner_pid)
        except ValueError:
            continue
        if process_fingerprint(pid) == owner_fingerprint:
            continue  # the process that started this container is still alive

        name = container.name
        try:
            container.remove(force=True)
        except NotFound:
            continue
        removed.append(name)
    return removed


def free_port() -> int:
    """A port of this machine nobody listens on, below the ones the system hands
    out by itself (32768 and up): a service that restarts leaves its port free
    for seconds, and any other program asking for "a port" could get it."""
    while True:
        port = random.randrange(15000, 32000)  # noqa: S311 -- no secret
        with socket.socket() as s:
            try:
                s.bind(("0.0.0.0", port))  # noqa: S104 -- as Docker binds it
            except OSError:
                continue
        return port


def last_words(container: DockerContainer, lines: int = 200) -> str:
    """Whether a container still runs, and what its log ends on: what a test
    that waited for it in vain has to show."""
    wrapped = container.get_wrapped_container()
    wrapped.reload()
    log = wrapped.logs(tail=lines).decode("utf-8", "replace")
    return f"{container.image} ({wrapped.name}) is {wrapped.status}\n{digest_log(log)}"


def digest_log(log: str) -> str:
    """The end of a service's log for a person: each kind of warning or error
    once with how often it came, then the last lines, all of them short. JSON
    lines of the server and of PostIMAP are read, anything else stays."""
    troubles: dict[str, int] = {}
    recent: deque[str] = deque(maxlen=_RECENT_LINES)
    for line in log.splitlines():
        trouble, said = _read_log_line(line)
        if trouble:
            # Moved to the end: the latest kind is what a failure is about.
            troubles[said] = troubles.pop(said, 0) + 1
        else:
            recent.append(said)
    parts = [f"  {count}x {said}" for said, count in troubles.items()][-_TROUBLES:]
    return "\n".join([*parts, *(f"  {said}" for said in recent)])


def _read_log_line(line: str) -> tuple[bool, str]:
    """Whether a log line reports trouble, and what it says without its time."""
    try:
        entry = json.loads(line)
    except ValueError:
        entry = None
    if not isinstance(entry, dict):
        return False, line[:_LINE_LENGTH]
    level = entry.pop("level", "")
    trouble = level in ("WARNING", "ERROR", "CRITICAL") or (isinstance(level, int) and level >= 40)
    said = str(entry.pop("message", None) or entry.pop("msg", "")).strip()
    if exception := entry.pop("exception", None):
        said += " | " + _type_of_exception(str(exception))
    dull = ("timestamp", "time", "pid", "hostname", "name", "color_message")
    rest = {k: v for k, v in entry.items() if v is not None and k not in dull}
    return trouble, f"{level} {said} {json.dumps(rest) if rest else ''}".rstrip()[:_LINE_LENGTH]


def _type_of_exception(traceback: str) -> str:
    """The line of a traceback that names the error."""
    named = [line for line in traceback.splitlines() if re.match(r"[\w.]+: ", line)]
    return named[-1] if named else traceback.splitlines()[-1]
