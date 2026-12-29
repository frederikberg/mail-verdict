"""Who gets keys on Kubernetes, against an API server that answers from recorded answers.

The pod and the token review in fixtures/ are what a kind cluster returned for the app pod of
manifests.py; tests/cluster asks a real API server the same questions.
"""

from __future__ import annotations

import datetime
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from manifests import AUDIENCE, CHANGES, NAMESPACE, caller_pod, changed

from mail_verdict_keeper.gate import Caller, RefusedError, UnavailableError
from mail_verdict_keeper.kube import REVIEW_EVERY, Api, KubernetesGate
from mail_verdict_keeper.sealing import b64

FIXTURES = Path(__file__).with_name("fixtures")
POD = json.loads((FIXTURES / "pod.json").read_text())
REVIEW = json.loads((FIXTURES / "token_review.json").read_text())
ADDRESS = POD["status"]["podIP"]
APP = Caller("app", ADDRESS, POD["metadata"]["uid"])
KEY, OTHER_KEY = b"k" * 1216, b"o" * 1216


class Cluster:
    """An API server and a pod network that answer from what the test sets."""

    def __init__(self) -> None:
        """One app pod, as recorded, and its token."""
        self.pods: dict[str, Any] = {"app": json.loads(json.dumps(POD))}
        self.tokens = {"the app's token": REVIEW["status"]}
        self.shapes = {
            "keeper-shapes": {
                "app": {"serviceAccount": "app", "ports": [8091], "pod": caller_pod()}
            }
        }
        self.away = False
        self.shown = KEY
        self.now = 1000.0

    def api(self, request: httpx.Request) -> httpx.Response:
        """The API server."""
        if self.away:
            raise httpx.ConnectError("no route to the API server")
        path = request.url.path
        if path == "/apis/authentication.k8s.io/v1/tokenreviews":
            spec = json.loads(request.content)["spec"]
            refusal = {"user": {}, "error": "invalid bearer token"}
            status = self.tokens.get(spec["token"], refusal)
            return httpx.Response(201, json={"kind": "TokenReview", "status": status})
        shapes = self.shapes.get(path.removeprefix(f"/api/v1/namespaces/{NAMESPACE}/configmaps/"))
        if shapes is not None:
            return httpx.Response(200, json={"data": {"shapes.json": json.dumps(shapes)}})
        name = path.removeprefix(f"/api/v1/namespaces/{NAMESPACE}/pods/")
        if name in self.pods:
            return httpx.Response(200, json=self.pods[name])
        return httpx.Response(404, json={"kind": "Status", "code": 404})

    def network(self, request: httpx.Request) -> httpx.Response:
        """The pod network: only the app pod's own address shows a key."""
        if (request.url.host, request.url.port, request.url.path) != (ADDRESS, 8091, "/recipient"):
            raise httpx.ConnectError("nothing listens there")
        return httpx.Response(200, text=b64(self.shown))


def account(folder: Path) -> Path:
    """A service-account folder as a pod has it mounted."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "test")])
    now = datetime.datetime.now(datetime.UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    (folder / "ca.crt").write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    (folder / "namespace").write_text(NAMESPACE)
    (folder / "token").write_text("the keeper's own token")
    return folder


@pytest.fixture
def cluster() -> Cluster:
    """The recorded cluster."""
    return Cluster()


@pytest.fixture
def gate(cluster: Cluster, tmp_path: Path) -> KubernetesGate:
    """A keeper's gate in that cluster, with a clock the test moves."""
    api = Api("https://api.test", account(tmp_path))
    api._http = httpx.AsyncClient(
        base_url="https://api.test", transport=httpx.MockTransport(cluster.api)
    )
    gate = KubernetesGate(
        api, ["keeper-shapes", "sync-shape"], AUDIENCE, tmp_path / "token", lambda: cluster.now
    )
    gate._http = httpx.AsyncClient(transport=httpx.MockTransport(cluster.network))
    return gate


async def ask(gate: KubernetesGate, token: str = "the app's token") -> Caller:
    """What the gate makes of a request with this token."""
    return await gate.caller("/keys", {"authorization": f"Bearer {token}"}, b"{}", "10.9.9.9")


async def test_the_charts_pod_is_known_by_its_token_wherever_the_request_comes_from(
    gate: KubernetesGate,
) -> None:
    assert await ask(gate) == APP


@pytest.mark.parametrize("change", CHANGES)
async def test_a_pod_that_departs_from_the_chart_is_refused(
    gate: KubernetesGate, cluster: Cluster, change: str
) -> None:
    cluster.pods["app"]["spec"] = changed(change, POD["spec"])

    with pytest.raises(RefusedError, match="is not the chart's app pod"):
        await ask(gate)


async def test_a_token_the_api_server_does_not_vouch_for_is_refused(
    gate: KubernetesGate, cluster: Cluster
) -> None:
    with pytest.raises(RefusedError):
        await ask(gate, "a made-up token")

    other_audience = {**REVIEW["status"], "audiences": ["https://kubernetes.default.svc"]}
    cluster.tokens["the app's token for the API server"] = other_audience
    with pytest.raises(RefusedError):
        await ask(gate, "the app's token for the API server")

    user = {**REVIEW["status"]["user"], "username": f"system:serviceaccount:{NAMESPACE}:default"}
    cluster.tokens["another pod's token"] = {**REVIEW["status"], "user": user}
    with pytest.raises(RefusedError, match="has no role"):
        await ask(gate, "another pod's token")


async def test_each_chart_describes_its_own_pod_and_none_can_describe_another_charts(
    gate: KubernetesGate, cluster: Cluster
) -> None:
    app = cluster.shapes["keeper-shapes"].pop("app")
    with pytest.raises(RefusedError, match="has no role"):
        await ask(gate)

    cluster.shapes["sync-shape"] = {"app": app}
    assert await ask(gate) == APP

    cluster.shapes["keeper-shapes"]["app"] = app
    cluster.now += 2 * REVIEW_EVERY
    cluster.tokens["a newcomer's token"] = REVIEW["status"]
    with pytest.raises(UnavailableError):
        await ask(gate, "a newcomer's token")


async def test_a_token_whose_pod_was_replaced_is_refused(
    gate: KubernetesGate, cluster: Cluster
) -> None:
    cluster.pods["app"]["metadata"]["uid"] = "the uid of a later pod of the same name"

    with pytest.raises(RefusedError, match="is gone"):
        await ask(gate)


async def test_while_the_api_is_away_a_caller_checked_before_passes_and_no_other(
    gate: KubernetesGate, cluster: Cluster
) -> None:
    await ask(gate)
    cluster.tokens["a newcomer's token"] = REVIEW["status"]
    cluster.away = True
    cluster.now += 20 * REVIEW_EVERY

    assert await ask(gate) == APP
    with pytest.raises(UnavailableError):
        await ask(gate, "a newcomer's token")


async def test_a_caller_the_api_says_no_to_is_forgotten_at_once(
    gate: KubernetesGate, cluster: Cluster
) -> None:
    await ask(gate)
    cluster.now += 2 * REVIEW_EVERY
    cluster.pods["app"]["spec"] = changed("a debug container", POD["spec"])
    with pytest.raises(RefusedError):
        await ask(gate)

    cluster.away = True

    with pytest.raises(UnavailableError):
        await ask(gate)


async def test_keys_are_sealed_only_to_the_key_the_pods_own_address_shows(
    gate: KubernetesGate, cluster: Cluster
) -> None:
    caller = await ask(gate)

    assert await gate.recipient(caller, KEY, 8091) == KEY
    with pytest.raises(RefusedError, match="not the one the pod shows"):
        await gate.recipient(caller, OTHER_KEY, 8091)
    with pytest.raises(RefusedError, match="port 8092 is not one the app pod shows its key at"):
        await gate.recipient(caller, KEY, 8092)

    cluster.shown = OTHER_KEY
    assert await gate.recipient(caller, OTHER_KEY, 8091) == OTHER_KEY, "the app restarted"
