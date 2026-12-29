"""Search one process's memory for secrets, as an administrator of its machine can.

Usage: python memory_search.py PID < SECRETS      (SECRETS: JSON {"name": "hex", ...})

Reads every readable mapping through /proc/PID/mem, which needs root in the host's process
namespace. Prints one JSON object: megabytes read, mappings that refused, and for every secret
found the forms it was found in: "raw", "hex", "base64", and "piece" for eight bytes of it (a
freed block loses its first bytes to the allocator, so a whole-secret search misses leftovers).
"""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path


def read(pid: str) -> tuple[bytes, int]:
    """All readable mappings of a process, and how many refused."""
    parts, refused = [], 0
    with open(f"/proc/{pid}/mem", "rb", buffering=0) as memory:
        for line in Path(f"/proc/{pid}/maps").read_text().splitlines():
            span, permissions = line.split()[:2]
            if "r" not in permissions or "[v" in line:
                continue
            low, high = (int(end, 16) for end in span.split("-"))
            try:
                memory.seek(low)
                parts.append(memory.read(high - low))
            except OSError:
                refused += 1
    return b"\0".join(parts), refused


def forms(data: bytes, secret: bytes) -> list[str]:
    """The forms in which a secret, or a piece of it, lies in the data."""
    pieces = [secret[at : at + 8] for at in range(0, len(secret) - 7, 8)]
    looked_for = {
        "raw": [secret],
        "hex": [secret.hex().encode()],
        "base64": [base64.b64encode(secret)[: len(secret) * 4 // 3]],
        "piece": pieces,
    }
    return [name for name, values in looked_for.items() if any(v in data for v in values)]


def main() -> None:
    """Search and report."""
    secrets = {name: bytes.fromhex(value) for name, value in json.load(sys.stdin).items()}
    data, refused = read(sys.argv[1])
    found = {name: hit for name, secret in secrets.items() if (hit := forms(data, secret))}
    print(json.dumps({"megabytes": len(data) // 1_000_000, "refused": refused, "found": found}))


if __name__ == "__main__":
    main()
