"""Who gets keys on Kubernetes.

A caller sends the service-account token mounted for the keeper. The keeper has the API server
review it, which names the pod it is bound to; reads that pod and compares it with the shape the
chart produces for its role; and seals keys only to the public key that the pod itself shows at
its own address. So a token used from anywhere else gets nothing it can open, and a pod with
another container, command, environment or volume gets nothing at all.

A caller checked before keeps its answer while the API server cannot be reached, and loses it
the moment the API server says no. docs/kubernetes.md has the reasoning and the permissions.
"""

from __future__ import annotations

import hashlib
import json
import os
import ssl
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from mail_verdict_keeper.gate import Caller, RefusedError, TokenGate, UnavailableError
from mail_verdict_keeper.notice import say
from mail_verdict_keeper.sealing import unb64
from mail_verdict_keeper.shape import differences
from mail_verdict_keeper.wire import url

REVIEW_EVERY = 30.0
"""Seconds a checked caller is believed without asking the API server again."""
SHAPES_KEY = "shapes.json"
RECIPIENT_PATH = "/recipient"
_ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")
_POD_NAME = "authentication.kubernetes.io/pod-name"
_POD_UID = "authentication.kubernetes.io/pod-uid"
_API_PATIENCE = httpx.Timeout(2.0, connect=1.0)
_POD_PATIENCE = httpx.Timeout(1.0, connect=0.5)


class ApiError(Exception):
    """The API server gave no answer to go by: unreachable, failing, or refusing the keeper."""


class Api:
    """The three things the keeper asks the API server, as the service account of its own pod."""

    def __init__(self, base_url: str, account: Path = _ACCOUNT) -> None:
        """`account` is the folder with `token`, `ca.crt` and `namespace`."""
        self.namespace = (account / "namespace").read_text().strip()
        self._token_file = account / "token"
        tls = ssl.create_default_context(cafile=str(account / "ca.crt"))
        self._http = httpx.AsyncClient(base_url=base_url, verify=tls, timeout=_API_PATIENCE)

    @classmethod
    def in_cluster(cls) -> Api:
        """The API server of the cluster this pod runs in."""
        host, port = os.environ["KUBERNETES_SERVICE_HOST"], os.environ["KUBERNETES_SERVICE_PORT"]
        return cls(url(host, port, "").replace("http://", "https://"))

    async def _ask(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        """The JSON answer, None for "there is no such thing", ApiError for no answer at all."""
        headers = {"authorization": f"Bearer {self._token_file.read_text().strip()}"}
        try:
            reply = await self._http.request(method, path, json=body, headers=headers)
        except (httpx.HTTPError, OSError) as error:
            raise ApiError(f"{type(error).__name__}") from error
        if reply.status_code == 404:
            return None
        if reply.status_code >= 300:
            raise ApiError(f"HTTP {reply.status_code} for {path}")
        return reply.json()

    async def review(self, token: str, audience: str) -> dict[str, Any]:
        """The status of a token review for the keeper's audience."""
        body = {
            "apiVersion": "authentication.k8s.io/v1",
            "kind": "TokenReview",
            "spec": {"token": token, "audiences": [audience]},
        }
        answer = await self._ask("POST", "/apis/authentication.k8s.io/v1/tokenreviews", body)
        if answer is None:
            raise ApiError("the API server has no token reviews")
        status: dict[str, Any] = answer.get("status") or {}
        return status

    async def pod(self, name: str) -> dict[str, Any] | None:
        """A pod of the keeper's namespace, or None."""
        pod: dict[str, Any] | None = await self._ask(
            "GET", f"/api/v1/namespaces/{self.namespace}/pods/{name}"
        )
        return pod

    async def shapes(self, names: list[str]) -> dict[str, Any]:
        """The expected pods by role, from the ConfigMaps the charts wrote.

        One that does not exist leaves its roles unknown: the service it describes is not
        installed. Two that name the same role are no answer, since either could be the wrong one.
        """
        shapes: dict[str, Any] = {}
        for name in names:
            found = await self._ask("GET", f"/api/v1/namespaces/{self.namespace}/configmaps/{name}")
            if found is None:
                continue
            try:
                more: dict[str, Any] = json.loads(found["data"][SHAPES_KEY])
            except (TypeError, KeyError, ValueError) as error:
                raise ApiError(f"ConfigMap {name} has no usable {SHAPES_KEY}") from error
            if twice := shapes.keys() & more.keys():
                raise ApiError(f"ConfigMap {name} names the role {min(twice)} a second time")
            shapes |= more
        return shapes


@dataclass
class _Checked:
    """A pod that passed, the token it passed with, and the keys its address has shown."""

    caller: Caller
    token: bytes
    ports: list[int]
    at: float
    keys: dict[int, bytes] = field(default_factory=dict)


class KubernetesGate(TokenGate):
    """Token review, pod shape, and keys sealed only to what the pod's own address shows."""

    def __init__(
        self,
        api: Api,
        shapes: list[str],
        audience: str,
        token_file: Path,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """`shapes` names the ConfigMaps, `token_file` the token this copy shows to other copies."""
        super().__init__(token_file)
        self._api, self._shapes, self._audience, self._clock = api, shapes, audience, clock
        self._pods: dict[str, _Checked] = {}
        self._http = httpx.AsyncClient(timeout=_POD_PATIENCE)

    async def caller(self, path: str, headers: dict[str, str], body: bytes, remote: str) -> Caller:
        """The pod behind the token, checked now or, while the API server is away, before."""
        scheme, _, token = headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise RefusedError("no token")
        digest = hashlib.sha256(token.encode()).digest()
        known = next((c for c in self._pods.values() if c.token == digest), None)
        if known and self._clock() - known.at < REVIEW_EVERY:
            return known.caller
        try:
            checked = await self._check(token, digest)
        except ApiError as error:
            say(f"the Kubernetes API gives no answer ({error}): only callers checked before pass")
            if known:
                return known.caller
            raise UnavailableError from error
        except RefusedError as error:
            if known:
                del self._pods[known.caller.pod]
            say(f"refused a caller: {error}")
            raise
        if known and known.caller == checked.caller:
            checked.keys = known.keys
        self._pods[checked.caller.pod] = checked
        return checked.caller

    async def _check(self, token: str, digest: bytes) -> _Checked:
        """Review the token, read its pod, compare the pod with its role's shape."""
        status = await self._api.review(token, self._audience)
        if not status.get("authenticated") or self._audience not in status.get("audiences", []):
            raise RefusedError("the token is not valid for the keeper")
        user = status.get("user") or {}
        prefix = f"system:serviceaccount:{self._api.namespace}:"
        username = str(user.get("username", ""))
        extra = user.get("extra") or {}
        if not username.startswith(prefix) or _POD_NAME not in extra or _POD_UID not in extra:
            raise RefusedError(f"'{username}' is not a pod's service account of this namespace")
        name, uid = extra[_POD_NAME][0], extra[_POD_UID][0]
        shapes = await self._api.shapes(self._shapes)
        account = username.removeprefix(prefix)
        role = next((r for r, s in shapes.items() if s.get("serviceAccount") == account), None)
        if role is None:
            raise RefusedError(f"service account '{account}' has no role")
        pod = await self._api.pod(name)
        if pod is None or pod["metadata"]["uid"] != uid or "deletionTimestamp" in pod["metadata"]:
            raise RefusedError(f"pod {name} is gone")
        differing = differences(shapes[role]["pod"], pod["spec"])
        if differing:
            raise RefusedError(f"pod {name} is not the chart's {role} pod: {', '.join(differing)}")
        address = (pod.get("status") or {}).get("podIP")
        if not address:
            raise RefusedError(f"pod {name} has no address")
        ports = [int(port) for port in shapes[role]["ports"]]
        return _Checked(Caller(role, address, uid), digest, ports, self._clock())

    async def recipient(self, caller: Caller, public: bytes, port: int) -> bytes:
        """The key named in the request, once the pod's own address has shown the same key."""
        checked = self._pods[caller.pod]
        if port not in checked.ports:
            raise RefusedError(f"port {port} is not one the {caller.role} pod shows its key at")
        if checked.keys.get(port) != public:
            try:
                reply = await self._http.get(url(caller.address, port, RECIPIENT_PATH))
                shown = unb64(reply.text.strip())
            except (httpx.HTTPError, ValueError) as error:
                raise RefusedError(f"the {caller.role} pod shows no key at port {port}") from error
            if shown != public:
                say(f"refused keys for the {caller.role} pod: the request names another key")
                raise RefusedError("the key named is not the one the pod shows")
            checked.keys[port] = public
        return public

    def sign_reply(self, caller: Caller, request: bytes, reply: bytes) -> dict[str, str]:
        """Nothing: a reply is plain, the keys in it are sealed."""
        return {}
