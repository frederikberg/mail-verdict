"""The pods of the cluster tests, written the way a chart writes its pod templates.

Not a test module. `changed` makes the departures from the app's pod that a keeper must refuse.
"""

from __future__ import annotations

import copy
from typing import Any

IMAGE = "mail-verdict-keeper:test"
NAMESPACE = "keeper-test"
AUDIENCE = "mail-verdict-keeper"
KEEPERS = f"keeper.{NAMESPACE}.svc.cluster.local:8090"
Manifest = dict[str, Any]

CHANGES = [
    "another container",
    "another command",
    "a proxy variable",
    "another value of a variable",
    "another volume",
    "another config map in the same volume",
    "a shared process namespace",
    "a debug container",
    "a container that runs first",
    "a command run at start",
    "names that resolve elsewhere",
]

TOKEN_VOLUME: Manifest = {
    "name": "keeper-token",
    "projected": {
        "sources": [
            {
                "serviceAccountToken": {
                    "audience": AUDIENCE,
                    "expirationSeconds": 3600,
                    "path": "token",
                }
            }
        ]
    },
}
API_VOLUME: Manifest = {
    "name": "api-access",
    "projected": {
        "sources": [
            {"serviceAccountToken": {"expirationSeconds": 3600, "path": "token"}},
            {
                "configMap": {
                    "name": "kube-root-ca.crt",
                    "items": [{"key": "ca.crt", "path": "ca.crt"}],
                }
            },
            {
                "downwardAPI": {
                    "items": [
                        {"path": "namespace", "fieldRef": {"fieldPath": "metadata.namespace"}}
                    ]
                }
            },
        ]
    },
}
RESTRICTED: Manifest = {
    "allowPrivilegeEscalation": False,
    "capabilities": {"drop": ["ALL"]},
    "readOnlyRootFilesystem": True,
    "runAsNonRoot": True,
    "seccompProfile": {"type": "RuntimeDefault"},
}


def keeper_pod() -> Manifest:
    """The pod spec of a keeper copy, as a chart would write it."""
    return {
        "serviceAccountName": "keeper",
        "automountServiceAccountToken": False,
        "containers": [
            {
                "name": "keeper",
                "image": IMAGE,
                "imagePullPolicy": "Never",
                "env": [
                    {"name": "KEEPER_GATE", "value": "kubernetes"},
                    {"name": "KEEPER_SHAPES", "value": "keeper-shapes"},
                    {"name": "KEEPER_AUDIENCE", "value": AUDIENCE},
                    {"name": "KEEPER_TOKEN", "value": "/var/run/secrets/keeper/token"},
                    {"name": "KEEPER_COPIES", "value": "3"},
                    {"name": "KEEPER_PEERS", "value": KEEPERS},
                ],
                "ports": [{"containerPort": 8090}],
                "readinessProbe": {"httpGet": {"path": "/ready", "port": 8090}, "periodSeconds": 1},
                "securityContext": RESTRICTED,
                "volumeMounts": [
                    {"name": "keeper-token", "mountPath": "/var/run/secrets/keeper"},
                    {
                        "name": "api-access",
                        "mountPath": "/var/run/secrets/kubernetes.io/serviceaccount",
                    },
                ],
            }
        ],
        "volumes": [TOKEN_VOLUME, API_VOLUME],
    }


def caller_pod(account: str = "app", **environment: str) -> Manifest:
    """The pod spec of a caller: the keeper's image running caller.py as the app."""
    env = {"CALLER": "app", "KEEPERS": KEEPERS, "RECIPIENT_PORT": "8091", "PYTHONPATH": "/caller"}
    env |= {"TOKEN": "/var/run/secrets/keeper/token", **environment}
    return {
        "serviceAccountName": account,
        "automountServiceAccountToken": False,
        "containers": [
            {
                "name": "app",
                "image": IMAGE,
                "imagePullPolicy": "Never",
                "command": ["python", "/caller/caller.py"],
                "env": [{"name": name, "value": value} for name, value in env.items()],
                "securityContext": {**RESTRICTED, "readOnlyRootFilesystem": False},
                "volumeMounts": [
                    {"name": "keeper-token", "mountPath": "/var/run/secrets/keeper"},
                    {"name": "caller", "mountPath": "/caller"},
                ],
            }
        ],
        "volumes": [TOKEN_VOLUME, {"name": "caller", "configMap": {"name": "caller"}}],
    }


def changed(change: str, spec: Manifest) -> Manifest:
    """A copy of the app's pod spec with one thing about it changed."""
    assert change in CHANGES
    spec = copy.deepcopy(spec)
    container = spec["containers"][0]
    if change == "another container":
        spec["containers"].append({"name": "beside", "image": IMAGE, "command": ["sleep", "600"]})
    elif change == "another command":
        container["command"] = ["python", "-u", "/caller/caller.py"]
    elif change == "a proxy variable":
        container["env"].append({"name": "HTTPS_PROXY", "value": "http://elsewhere:3128"})
    elif change == "another volume":
        spec["volumes"].append({"name": "more", "emptyDir": {}})
        container["volumeMounts"].append({"name": "more", "mountPath": "/more"})
    elif change == "a shared process namespace":
        spec["shareProcessNamespace"] = True
    elif change == "a debug container":
        spec["ephemeralContainers"] = [{"name": "debugger", "image": "busybox"}]
    elif change == "a container that runs first":
        spec["initContainers"] = [{"name": "first", "image": IMAGE, "command": ["true"]}]
    elif change == "a command run at start":
        container["lifecycle"] = {"postStart": {"exec": {"command": ["sh", "-c", "true"]}}}
    elif change == "another value of a variable":
        container["env"][1]["value"] = "elsewhere:8090"
    elif change == "another config map in the same volume":
        spec["volumes"][1]["configMap"]["name"] = "other"
    elif change == "names that resolve elsewhere":
        spec["hostAliases"] = [{"ip": "10.9.9.9", "hostnames": ["keeper"]}]
    return spec
