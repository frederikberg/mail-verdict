"""Whether a pod is the pod its chart produces.

Compared is a projection of the pod's spec: every field through which code, configuration or a
network destination can be put into a pod without changing its image. The projection is taken of
the expected spec and of the live one alike, so the expected spec is simply the chart's own pod
template. Fields outside the projection are ignored: the API server fills in defaults there, and
a cluster upgrade that adds one must not lock everybody out.
"""

from __future__ import annotations

from typing import Any

Spec = dict[str, Any]

_SWITCHES = ("hostNetwork", "hostPID", "hostIPC", "shareProcessNamespace")
_PROBES = ("livenessProbe", "readinessProbe", "startupProbe")
_FILLED_IN = ("apiVersion", "defaultMode", "divisor")


def _without_defaults(value: Any) -> Any:
    """A reference as the template wrote it: without the fields the API server adds."""
    if isinstance(value, dict):
        return {k: _without_defaults(v) for k, v in value.items() if k not in _FILLED_IN}
    if isinstance(value, list):
        return [_without_defaults(item) for item in value]
    return value


def _container(container: Spec) -> Spec:
    """What decides which code a container runs, with what, and what it can reach."""
    return {
        "name": container.get("name"),
        "image": container.get("image"),
        "command": container.get("command") or [],
        "args": container.get("args") or [],
        "workingDir": container.get("workingDir") or "",
        "env": [
            {
                "name": entry.get("name"),
                "value": entry.get("value") or "",
                "valueFrom": _without_defaults(entry.get("valueFrom") or {}),
            }
            for entry in container.get("env") or []
        ],
        "envFrom": _without_defaults(container.get("envFrom") or []),
        "volumeMounts": [
            {
                "name": mount.get("name"),
                "mountPath": mount.get("mountPath"),
                "subPath": mount.get("subPath") or mount.get("subPathExpr") or "",
            }
            for mount in container.get("volumeMounts") or []
        ],
        "volumeDevices": container.get("volumeDevices") or [],
        "lifecycle": container.get("lifecycle") or {},
        "exec probes": [probe for probe in _PROBES if "exec" in (container.get(probe) or {})],
        "privileged": bool((container.get("securityContext") or {}).get("privileged")),
        "restartPolicy": container.get("restartPolicy") or "",
    }


def projection(spec: Spec) -> Spec:
    """The compared part of a pod spec."""
    return {
        "switched on": [switch for switch in _SWITCHES if spec.get(switch)],
        "containers": [_container(c) for c in spec.get("containers") or []],
        "initContainers": [_container(c) for c in spec.get("initContainers") or []],
        "ephemeralContainers": [c.get("name") for c in spec.get("ephemeralContainers") or []],
        "volumes": {
            volume.get("name"): _without_defaults({k: v for k, v in volume.items() if k != "name"})
            for volume in spec.get("volumes") or []
        },
        "hostAliases": spec.get("hostAliases") or [],
        "dnsPolicy": spec.get("dnsPolicy") or "ClusterFirst",
        "dnsConfig": spec.get("dnsConfig") or {},
    }


def _differing(expected: Any, live: Any, path: str) -> list[str]:
    """The paths at which two projections differ."""
    if isinstance(expected, dict) and isinstance(live, dict):
        return [
            found
            for key in sorted(expected.keys() | live.keys(), key=str)
            for found in _differing(expected.get(key), live.get(key), f"{path}.{key}")
        ]
    if isinstance(expected, list) and isinstance(live, list) and len(expected) == len(live):
        return [
            found
            for index, (a, b) in enumerate(zip(expected, live))
            for found in _differing(a, b, f"{path}[{index}]")
        ]
    return [] if expected == live else [path]


def differences(expected: Spec, live: Spec) -> list[str]:
    """Where a live pod departs from the expected one; empty when it is the chart's pod."""
    return _differing(projection(expected), projection(live), "spec")
