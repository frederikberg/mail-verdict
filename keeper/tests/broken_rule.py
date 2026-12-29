"""A keeper whose store has forgotten the version rule.

Not a test module: test_copies.py starts it in place of the real service and expects its trials
to notice.
"""

from __future__ import annotations

from mail_verdict_keeper import server
from mail_verdict_keeper.memory import Secret
from mail_verdict_keeper.store import Store, Version


def fits(self: Store, person: str, version: Version) -> bool:
    """Every version is as good as any other."""
    return True


def get(self: Store, person: str, version: Version) -> Secret | None:
    """The key with this id, whatever generation it was unlocked under."""
    self.settle(person, version)
    held = self._held.get(person, {}).get(version.key_id)
    return held.key if held else None


Store._fits = fits  # type: ignore[method-assign]
Store.get = get  # type: ignore[method-assign]

if __name__ == "__main__":
    server.main()
