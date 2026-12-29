"""
An install from the charts and their example files, in a throwaway cluster.

Needs Docker, `kind`, `kubectl` and `helm`; it fails, never skips, without them.
The cluster has a kubeconfig of its own, so no other one is ever talked to.
"""

from __future__ import annotations

import json
import secrets
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from tests.install.conftest import REPORTS
from tests.install.visitor import ROOT, Visitor, next_release, run, server_image
from tests.setup.auth import AUDIENCE, OWNER_SUBJECT, TestIssuer
from tests.setup.built_images import keeper_image, postimap_image, postimap_source
from tests.setup.containers import DOVECOT_IMAP_PORT, DOVECOT_LMTP_PORT, DOVECOT_PASSWORD
from tests.setup.images import CNPG_RELEASE, DOVECOT_IMAGE
from tests.setup.runtime import digest_log, free_port
from tests.setup.waiting import wait_for

CLUSTER = "mail-verdict-install-test"
CHART = ROOT / "charts" / "mail-verdict"
OPERATOR = (
    f"https://github.com/cloudnative-pg/cloudnative-pg/releases/download/{CNPG_RELEASE}/"
    f"cnpg-{CNPG_RELEASE.removeprefix('v')}.yaml"
)
KEEPER = "app.kubernetes.io/name=mail-verdict-keeper"
WORLD = "world"
HTTPS_NODE_PORTS = {"mail": 30443, "again": 30444}
LMTP_NODE_PORT = 30024


class Cluster:
    """The throwaway cluster, reached only through its own kubeconfig."""

    def __init__(self, folder: Path) -> None:
        """Nothing runs yet; `folder` gets the kubeconfig and values files."""
        self.folder, self._kubeconfig = folder, str(folder / "kubeconfig")
        self.ports = {name: free_port() for name in (*HTTPS_NODE_PORTS, "lmtp")}
        self.instance_key = secrets.token_hex(32)

    def create(self, images: list[str]) -> None:
        """One node, with ports of this machine leading to what the test calls."""
        node_ports = {**HTTPS_NODE_PORTS, "lmtp": LMTP_NODE_PORT}
        config = self._file("kind.yaml", {
            "kind": "Cluster", "apiVersion": "kind.x-k8s.io/v1alpha4",
            "nodes": [{"role": "control-plane", "extraPortMappings": [
                {"containerPort": node_ports[name], "hostPort": port,
                 "listenAddress": "127.0.0.1"} for name, port in self.ports.items()
            ]}],
        })
        run("kind", "create", "cluster", "--name", CLUSTER, "--kubeconfig", self._kubeconfig,
            "--config", config, "--wait", "180s")
        run("kind", "load", "docker-image", *images, "--name", CLUSTER)

    def remove(self) -> None:
        """Take it away."""
        subprocess.run(["kind", "delete", "cluster", "--name", CLUSTER], capture_output=True)

    def _file(self, name: str, content: Any) -> str:
        path = self.folder / name
        path.write_text(yaml.safe_dump(content))
        return str(path)

    def kubectl(self, *arguments: str, stdin: bytes | None = None) -> bytes:
        """One kubectl command."""
        return run("kubectl", "--kubeconfig", self._kubeconfig, *arguments, stdin=stdin)

    def apply(self, *manifests: dict[str, Any], namespace: str) -> None:
        """Create or update objects."""
        document = {"apiVersion": "v1", "kind": "List", "items": list(manifests)}
        self.kubectl("apply", "-n", namespace, "-f", "-", stdin=json.dumps(document).encode())

    def get(self, *arguments: str) -> list[dict[str, Any]]:
        """The objects a `kubectl get` names."""
        found: list[dict[str, Any]] = json.loads(self.kubectl("get", *arguments, "-o", "json"))[
            "items"
        ]
        return found

    def helm(self, namespace: str, release: str, chart: Path, *values: str, **sets: str) -> None:
        """Install or upgrade a release and wait until it is ready."""
        run("helm", "--kubeconfig", self._kubeconfig, "upgrade", "--install", release, str(chart),
            "--namespace", namespace, "--wait", "--timeout", "9m",
            *(part for file in values for part in ("-f", file)),
            *(part for name, value in sets.items()
              for part in ("--set-string", f"{name.replace('__', '.')}={value}")))

    # --- what the example files install -----------------------------------------------------

    def database(self, namespace: str) -> None:
        """examples/cnpg-cluster.yaml with its placeholders filled in, on one node."""
        text = (CHART / "examples" / "cnpg-cluster.yaml").read_text()
        for placeholder, value in {
            "replace-with-a-generated-password": secrets.token_hex(16),
            "replace-with-another-generated-password": secrets.token_hex(16),
            "replace-with-64-hex-characters": self.instance_key,
            "instances: 3": "instances: 1", "size: 20Gi": "size: 1Gi",
        }.items():
            assert placeholder in text
            text = text.replace(placeholder, value)
        self.kubectl("create", "namespace", namespace)
        self.kubectl("apply", "-n", namespace, "-f", "-", stdin=text.encode())
        self.kubectl("wait", "-n", namespace, "--for=condition=Ready", "cluster/mail-postgres",
                     "--timeout=8m")

    def sync(self, namespace: str) -> None:
        """PostIMAP by its own chart and the example values."""
        repository, _, tag = postimap_image().rpartition(":")
        values = yaml.safe_load((CHART / "examples" / "postimap-values.yaml").read_text())
        values["config"]["database"]["host"] = f"mail-postgres-rw.{namespace}.svc"
        # The mail server here has a certificate it made itself.
        values["config"]["imap"] = {"tls_reject_unauthorized": False}
        values["config"]["sync"] = {"interval_seconds": 5}
        values["image"] = {"repository": repository, "tag": tag, "pullPolicy": "Never"}
        with postimap_source() as source:
            self.helm(namespace, "postimap", source / "charts" / "postimap",
                      self._file(f"postimap-{namespace}.yaml", values))

    def app(self, namespace: str, issuer: TestIssuer, server: str, keeper: str) -> None:
        """The app and the keeper."""
        def image(name: str) -> dict[str, str]:
            repository, _, tag = name.rpartition(":")
            return {"repository": repository, "tag": tag, "pullPolicy": "Never"}

        self.helm(namespace, "mail-verdict", CHART, self._file(f"values-{namespace}.yaml", {
            "image": image(server), "keeper": {"image": image(keeper)},
            "existingSecret": "mail-verdict-secrets",
            "databaseTls": {"caSecret": {"name": "mail-postgres-ca", "key": "ca.crt"}},
            "persistence": {"size": "1Gi"},
            "config": {"auth": {
                "issuer": issuer.issuer, "jwks_url": f"http://issuer.{WORLD}:8000/jwks",
                "audiences": [AUDIENCE], "owner_subjects": [OWNER_SUBJECT],
            }},
        }))

    def open_to_this_machine(self, namespace: str) -> str:
        """The way in from outside, where an ingress controller would be; its address."""
        self.apply(_service(
            "from-outside", {"app.kubernetes.io/name": "mail-verdict"}, 8080,
            HTTPS_NODE_PORTS[namespace],
        ), namespace=namespace)
        return f"https://127.0.0.1:{self.ports[namespace]}"

    def world(self, issuer: TestIssuer) -> None:
        """A mail server and the sign-in service's key set."""
        self.kubectl("create", "namespace", WORLD)
        jwks = {"jwks": httpx.get(issuer.jwks_url).text}
        self.apply(
            {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "jwks"}, "data": jwks},
            _pod("dovecot", {
                "image": DOVECOT_IMAGE, "env": [{"name": "USER_PASSWORD",
                                                 "value": DOVECOT_PASSWORD}],
            }),
            _pod("issuer", {
                "image": keeper_image(),
                "command": ["python", "-m", "http.server", "8000", "-d", "/served"],
                "volumeMounts": [{"name": "jwks", "mountPath": "/served"}],
            }, volumes=[{"name": "jwks", "configMap": {"name": "jwks"}}]),
            _service("dovecot", {"app": "dovecot"}, DOVECOT_IMAP_PORT),
            _service("lmtp", {"app": "dovecot"}, DOVECOT_LMTP_PORT, LMTP_NODE_PORT),
            _service("issuer", {"app": "issuer"}, 8000),
            namespace=WORLD,
        )

    def keepers(self, namespace: str) -> dict[str, int]:
        """The keeper's copies that are ready, and how often each was restarted."""
        return {
            pod["metadata"]["uid"]: status["restartCount"]
            for pod in self.get("pods", "-n", namespace, "-l", KEEPER)
            for status in pod["status"].get("containerStatuses", []) if status["ready"]
        }

    def report(self) -> str:
        """What every pod of the installs says about itself."""
        said = []
        for namespace in (*HTTPS_NODE_PORTS, WORLD):
            for pod in self.get("pods", "-n", namespace):
                name = pod["metadata"]["name"]
                log = subprocess.run(
                    ["kubectl", "--kubeconfig", self._kubeconfig, "logs", "-n", namespace, name,
                     "--all-containers", "--tail=200"], capture_output=True, text=True,
                ).stdout
                state = json.dumps(pod["status"].get("containerStatuses", []))[:400]
                said.append(f"{namespace}/{name} {pod['status']['phase']} {state}\n"
                            f"{digest_log(log)}")
        return "\n\n".join(said)


def _pod(name: str, container: dict[str, Any], **spec: Any) -> dict[str, Any]:
    container = {"name": name, "imagePullPolicy": "IfNotPresent", **container}
    return {
        "apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "labels": {"app": name}},
        "spec": {"containers": [container], **spec},
    }


def _service(
    name: str, selector: dict[str, str], port: int, node_port: int | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {"port": port}
    spec: dict[str, Any] = {"selector": selector, "ports": [entry]}
    if node_port is not None:
        entry["nodePort"], spec["type"] = node_port, "NodePort"
    return {"apiVersion": "v1", "kind": "Service", "metadata": {"name": name}, "spec": spec}


@pytest.fixture(scope="module")
def cluster(
    _container_runtime: None, auth_issuer: TestIssuer, tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[Cluster]:
    """The cluster with the database operator and the world around an install,
    removed afterwards."""
    made = Cluster(tmp_path_factory.mktemp("cluster"))
    server, keeper = server_image(), keeper_image()
    made.remove()
    try:
        # Only what was built here: `kind load` fails on a pulled image of which this machine has
        # one platform, and the node can pull those itself.
        made.create([server, next_release(server), keeper, next_release(keeper),
                     postimap_image()])
        REPORTS.append(made.report)
        made.kubectl("apply", "--server-side", "-f", "-",
                     stdin=httpx.get(OPERATOR, follow_redirects=True, timeout=60).content)
        made.kubectl("rollout", "status", "-n", "cnpg-system",
                     "deployment/cnpg-controller-manager", "--timeout=5m")
        made.world(auth_issuer)
        yield made
    finally:
        REPORTS.clear()
        made.remove()


@pytest.fixture(scope="module")
def ada(cluster: Cluster, auth_issuer: TestIssuer) -> Visitor:
    """The owner of a fresh install, set up, with a mail that was read."""
    cluster.database("mail")
    cluster.sync("mail")
    cluster.app("mail", auth_issuer, server_image(), keeper_image())
    person = Visitor(cluster.open_to_this_machine("mail"), auth_issuer, OWNER_SUBJECT)
    person.wait_up()
    person.set_up()
    person.gets_mail("Tulips on Friday", "They open at ten.", cluster.ports["lmtp"])
    person.add_mailbox(f"dovecot.{WORLD}")
    assert person.reads("Tulips on Friday") == "They open at ten."
    return person


@pytest.mark.timeout(2400)
def test_a_release_of_the_app_restarts_no_keeper_and_locks_nobody(
    cluster: Cluster, ada: Visitor, auth_issuer: TestIssuer,
) -> None:
    before = cluster.keepers("mail")
    assert len(before) == 3

    cluster.app("mail", auth_issuer, next_release(server_image()), keeper_image())
    ada.wait_up()

    assert cluster.keepers("mail") == before
    assert ada.reads("Tulips on Friday") == "They open at ten.", "without any device's part in it"


@pytest.mark.timeout(2400)
def test_a_release_of_the_keeper_locks_nobody(
    cluster: Cluster, ada: Visitor, auth_issuer: TestIssuer,
) -> None:
    before = cluster.keepers("mail")
    server = next_release(server_image())

    cluster.app("mail", auth_issuer, server, next_release(keeper_image()))

    after = cluster.keepers("mail")
    assert len(after) == 3 and not after.keys() & before.keys()
    # An app that starts now knows nobody's keys and gets them from the new copies.
    cluster.kubectl("rollout", "restart", "-n", "mail", "deployment/mail-verdict")
    cluster.kubectl("rollout", "status", "-n", "mail", "deployment/mail-verdict", "--timeout=5m")
    ada.wait_up()
    assert ada.reads("Tulips on Friday") == "They open at ten."


@pytest.mark.timeout(600)
def test_nobody_else_gets_near_the_keeper(cluster: Cluster, ada: Visitor) -> None:
    before = cluster.keepers("mail")
    for account in ("mail-verdict", "postimap", "mail-verdict-keeper", "default"):
        for action in (("create", "pods/exec"), ("update", "pods/ephemeralcontainers"),
                       ("get", "secrets"), ("update", "configmaps")):
            answer = subprocess.run(
                ["kubectl", "--kubeconfig", str(cluster.folder / "kubeconfig"), "auth", "can-i",
                 *action, "-n", "mail", f"--as=system:serviceaccount:mail:{account}"],
                capture_output=True, text=True,
            )
            assert answer.stdout.strip() == "no", f"{account} may {' '.join(action)}"

    # From a pod that is none of the three, the port does not answer at all.
    ask = (
        "import socket, sys\n"
        "try: socket.create_connection((sys.argv[1], 8090), 5)\n"
        "except TimeoutError: print('nothing answers')\n"
        "else: print('connected')"
    )
    address = cluster.get("pods", "-n", "mail", "-l", KEEPER)[0]["status"]["podIP"]
    cluster.apply(_pod("stranger", {
        "image": keeper_image(), "command": ["python", "-c", ask, address],
    }, restartPolicy="Never"), namespace="mail")
    said = wait_for(
        lambda: cluster.kubectl("logs", "-n", "mail", "stranger").decode().strip()
        if cluster.get("pods", "-n", "mail", "--field-selector",
                       "metadata.name=stranger,status.phase=Succeeded") else None,
        timeout_s=90, description="the stranger has tried",
    )
    assert said == "nothing answers"
    assert cluster.keepers("mail") == before


@pytest.mark.timeout(2400)
def test_a_backup_restored_into_a_fresh_install_is_opened_by_a_device(
    cluster: Cluster, ada: Visitor, auth_issuer: TestIssuer,
) -> None:
    database = ("-c", "postgres", "mail-postgres-1", "--")
    backup = cluster.kubectl(
        "exec", "-n", "mail", *database, "pg_dump", "-U", "postgres", "-d", "postimap", "-Fc",
    )
    # Everything is gone but the backup and the instance key, and the mail server.
    cluster.kubectl("delete", "namespace", "mail", "--timeout=5m")

    cluster.database("again")
    cluster.kubectl(
        "exec", "-i", "-n", "again", *database, "pg_restore", "-U", "postgres", "-d", "postimap",
        "--exit-on-error", stdin=backup,
    )
    cluster.sync("again")
    cluster.app("again", auth_issuer, server_image(), keeper_image())
    ada.go_to(cluster.open_to_this_machine("again"))
    ada.wait_up()

    assert ada.get("/api/accounts").status_code == 423, "nobody's key is in a backup"
    ada.unlock()
    assert ada.reads("Tulips on Friday") == "They open at ten."
    ada.gets_mail("Which gate?", "North or south?", cluster.ports["lmtp"])
    assert ada.reads("Which gate?") == "North or south?"
