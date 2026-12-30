"""What a send that neither worked nor failed is called.

PostIMAP reports a mail that some of its recipients will not get, one whose
copy did not reach the Sent folder, and one it cannot say whether the mail
server took. None of them is a failed send, and calling them one makes a
person send again what has already arrived. A mail that could not be put back
from the archive has lost nothing either.
"""

from __future__ import annotations

from typing import Any


def went_out_headline(
    action: str | None, error_class: str | None, detail: dict[str, Any] | None,
) -> str | None:
    """
    The words for such an outcome, None for a write that plainly failed.

    Args:
        action: The notification's action, None for an outbox row
        error_class: The kind of failure
        detail: The notification's detail; for `recipients`, `to` names those
            who will not get the mail
    """
    if action == "recipients":
        refused = ", ".join((detail or {}).get("to") or [])
        return f"Sent, but not to {refused}" if refused else "Sent, but not to everybody"
    if action == "sent_copy":
        return "Sent, but not filed in Sent"
    if action == "append":
        return "Not put back from the archive. The copy there is safe"
    if error_class == "unconfirmed":
        return "May have been sent"
    return None
