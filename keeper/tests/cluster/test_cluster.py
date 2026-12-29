"""Who gets keys on Kubernetes, against a real API server.

Needs Docker, `kind` and `kubectl`. One throwaway kind cluster per run, with a kubeconfig of its
own: three keeper copies as a chart would deploy them, and caller pods of several shapes.
"""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from manifests import IMAGE, NAMESPACE, Manifest, caller_pod, changed, keeper_pod

CLUSTER = "mail-verdict-keeper-test"
HERE = Path(__file__).resolve().parent
KEEPER = HERE.parent.parent
WHICH = ("its own key", "the app's key")


def named(kind: str, name: str, **rest: Any) -> Manifest:
    """A namespaced object."""
    version = "apps/v1" if kind == "Deployment" else "v1"
    if kind in ("Role", "RoleBinding", "ClusterRole", "ClusterRoleBinding"):
        version = "rbac.authorization.k8s.io/v1"
    metadata = {"name": name, "namespace": NAMESPACE, "labels": {"app": name}}
    return {"apiVersion": version, "kind": kind, "metadata": metadata, **rest}


def keeper_account(kind: str = "ServiceAccount") -> list[Manifest]:
    """Who a binding is for."""
    return [{"kind": kind, "name": "keeper", "namespace": NAMESPACE}]


REVIEWS = named(
    "ClusterRoleBinding",
    "keeper-test-token-reviews",
    roleRef={
        "apiGroup": "rbac.authorization.k8s.io",
        "kind": "ClusterRole",
        "name": "keeper-test-token-reviews",
    },
    subjects=keeper_account(),
)


def install() -> list[Manifest]:
    """Everything the keeper needs in a cluster: what its chart has to contain."""
    shapes = {
        "keeper": {"serviceAccount": "keeper", "ports": [8090], "pod": keeper_pod()},
        "app": {"serviceAccount": "app", "ports": [8091], "pod": caller_pod()},
    }
    files = {name: (HERE.parent / name).read_text() for name in ("world.py",)}
    files["caller.py"] = (HERE / "caller.py").read_text()
    reviews = [
        {"apiGroups": ["authentication.k8s.io"], "resources": ["tokenreviews"], "verbs": ["create"]}
    ]
    reads = [
        {"apiGroups": [""], "resources": ["pods"], "verbs": ["get"]},
        {
            "apiGroups": [""],
            "resources": ["configmaps"],
            "resourceNames": ["keeper-shapes"],
            "verbs": ["get"],
        },
    ]
    labels = {"app": "keeper"}
    return [
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": NAMESPACE}},
        *(named("ServiceAccount", name) for name in ("keeper", "app")),
        named("ClusterRole", "keeper-test-token-reviews", rules=reviews),
        REVIEWS,
        named("Role", "keeper", rules=reads),
        named(
            "RoleBinding",
            "keeper",
            roleRef={"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": "keeper"},
            subjects=keeper_account(),
        ),
        named("ConfigMap", "keeper-shapes", data={"shapes.json": json.dumps(shapes)}),
        named("ConfigMap", "caller", data=files),
        # Headless, and listing copies that are not ready: a copy being filled finds the others.
        named(
            "Service",
            "keeper",
            spec={
                "clusterIP": "None",
                "publishNotReadyAddresses": True,
                "selector": labels,
                "ports": [{"port": 8090}],
            },
        ),
        named(
            "Deployment",
            "keeper",
            spec={
                "replicas": 3,
                "selector": {"matchLabels": labels},
                "template": {"metadata": {"labels": labels}, "spec": keeper_pod()},
            },
        ),
    ]


class Cluster:
    """The throwaway cluster, reached only through its own kubeconfig."""

    def __init__(self, kubeconfig: Path) -> None:
        """`kubeconfig` is written by kind and names nothing else."""
        self._kubeconfig = kubeconfig

    def kubectl(self, *arguments: str, stdin: str | None = None, check: bool = True) -> str:
        """One kubectl command in the test namespace; its output."""
        command = ["kubectl", "--kubeconfig", str(self._kubeconfig), "-n", NAMESPACE, *arguments]
        done = subprocess.run(command, input=stdin, capture_output=True, text=True, timeout=300)
        if check and done.returncode:
            raise AssertionError(f"kubectl {' '.join(arguments[:3])}: {done.stderr.strip()}")
        return done.stdout

    def apply(self, *manifests: Manifest) -> None:
        """Create or update objects."""
        document = {"apiVersion": "v1", "kind": "List", "items": list(manifests)}
        self.kubectl("apply", "-f", "-", stdin=json.dumps(document))

    def run(self, name: str, spec: Manifest) -> None:
        """Start a pod, replacing one of the same name."""
        self.kubectl("delete", "pod", name, "--ignore-not-found", "--grace-period=0", "--force")
        self.apply(named("Pod", name, spec=spec))

    def lines(self, pod: str) -> list[dict[str, Any]]:
        """The JSON lines a caller pod has written."""
        log = self.kubectl("logs", pod, check=False)
        return [json.loads(line) for line in log.splitlines() if line.startswith("{")]

    def line(self, pod: str, wanted: str, after: int = 0, within: float = 90) -> dict[str, Any]:
        """The first line with the key `wanted` beyond round `after`; the log when none comes."""
        until = time.monotonic() + within
        while True:
            for line in self.lines(pod):
                if wanted in line and line.get("round", 1) > after:
                    return line
            if time.monotonic() > until:
                raise AssertionError(
                    f"{pod} wrote no '{wanted}':\n{self.kubectl('logs', pod, check=False)}"
                )
            time.sleep(1)

    def keeper_logs(self) -> str:
        """What the three copies have said."""
        return self.kubectl("logs", "-l", "app=keeper", "--tail=-1", "--prefix")


def kind(*arguments: str) -> None:
    """One kind command."""
    done = subprocess.run(["kind", *arguments], capture_output=True, text=True, timeout=600)
    if done.returncode:
        raise AssertionError(f"kind {arguments[0]}: {done.stderr.strip()}")


@pytest.fixture(scope="session")
def cluster(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Cluster]:
    """A kind cluster with three keeper copies, removed afterwards."""
    kubeconfig = tmp_path_factory.mktemp("kind") / "kubeconfig"
    subprocess.run(["docker", "build", "-q", "-t", IMAGE, str(KEEPER)], check=True, timeout=600)
    subprocess.run(["kind", "delete", "cluster", "--name", CLUSTER], capture_output=True)
    kind("create", "cluster", "--name", CLUSTER, "--kubeconfig", str(kubeconfig), "--wait", "120s")
    try:
        kind("load", "docker-image", IMAGE, "--name", CLUSTER)
        found = Cluster(kubeconfig)
        found.apply(*install())
        found.kubectl("rollout", "status", "deployment/keeper", "--timeout=180s")
        yield found
    finally:
        subprocess.run(["kind", "delete", "cluster", "--name", CLUSTER], capture_output=True)


@pytest.fixture(scope="session")
def app(cluster: Cluster) -> dict[str, Any]:
    """The chart's own app pod, once it has its keys: the line it wrote."""
    cluster.run("app", caller_pod())
    return cluster.line("app", "question")


def test_the_charts_own_pod_gets_its_keys_and_every_copy_holds_them(
    cluster: Cluster, app: dict[str, Any]
) -> None:
    assert app["result"] == "keys"
    assert (
        cluster.kubectl("get", "deployment", "keeper", "-o", "jsonpath={.status.readyReplicas}")
        == "3"
    )


@pytest.mark.parametrize("change", ["another container", "another command", "a proxy variable"])
def test_a_pod_of_another_shape_gets_nothing(
    cluster: Cluster, app: dict[str, Any], change: str
) -> None:
    name = change.replace(" ", "-")
    cluster.run(name, changed(change, caller_pod()))

    line = cluster.line(name, "result")

    assert line["result"].startswith("RefusedError"), line
    assert f"pod {name} is not the chart's app pod" in cluster.keeper_logs()


def test_a_stolen_token_gets_nothing_it_can_open(cluster: Cluster, app: dict[str, Any]) -> None:
    token = cluster.kubectl("exec", "app", "--", "cat", "/var/run/secrets/keeper/token").strip()
    spec = caller_pod(
        "default",
        CALLER="thief",
        STOLEN_TOKEN=token,
        QUESTION=json.dumps(app["question"]),
        APP_PUBLIC=app["public"],
    )
    cluster.run("thief", spec)
    until = time.monotonic() + 120
    while {"thief": "done"} not in cluster.lines("thief"):
        assert time.monotonic() < until, cluster.kubectl("logs", "thief", check=False)
        time.sleep(1)

    attempts = [line for line in cluster.lines("thief") if "status" in line]

    assert len(attempts) == 6, "three copies, asked twice each"
    assert not any(line["opens"] for line in attempts)
    statuses = {which: [a["status"] for a in attempts if a["thief"] == which] for which in WHICH}
    assert statuses["its own key"] == [403, 403, 403], "a key the app's pod does not show"
    assert statuses["the app's key"] == [200, 200, 200], "sealed to the app, useless to the thief"


def test_callers_checked_before_keep_their_keys_while_the_api_gives_no_answer(
    cluster: Cluster, app: dict[str, Any]
) -> None:
    cluster.kubectl("delete", "clusterrolebinding", REVIEWS["metadata"]["name"])
    try:
        until = time.monotonic() + 90
        while "the Kubernetes API gives no answer" not in cluster.keeper_logs():
            assert time.monotonic() < until, cluster.keeper_logs()
            time.sleep(2)
        last = cluster.lines("app")[-1]["round"]

        later = cluster.line("app", "result", after=last + 2)
        cluster.run("newcomer", caller_pod())
        newcomer = cluster.line("newcomer", "result")
    finally:
        cluster.apply(REVIEWS)

    assert later["result"] == "keys"
    assert newcomer["result"].startswith("UnreachableError"), newcomer
    assert cluster.line("newcomer", "question", within=120)["result"] == "keys"
