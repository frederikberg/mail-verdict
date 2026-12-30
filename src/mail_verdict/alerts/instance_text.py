"""
The words of an alert for whoever runs the server.

Such an alert belongs to nobody, so nobody's key can encrypt a text for it: the
row holds its kind and a short code, and the words are made from the two
whenever it is shown or pushed.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mail_verdict.database.models import Alert

PROVIDER_UNAVAILABLE = "provider_unavailable"
ACCOUNT_UNOWNED = "account_unowned"
ENCRYPTION_KEY_MISSING = "encryption_key_missing"


def words(alert: Alert) -> tuple[str | None, str | None]:
    """An alert's title and body: its own, or for one of the instance's those
    its kind and code stand for."""
    if alert.user_id is not None or alert.title is not None:
        return alert.title, alert.body
    code = alert.code or ""
    if alert.kind == PROVIDER_UNAVAILABLE:
        name, _, reason = code.rpartition(":")
        return "AI provider unavailable", f"{name} is suspended: {reason.replace('_', ' ')}"
    if alert.kind == ACCOUNT_UNOWNED:
        kind, _, account_id = code.partition(":")
        if kind == "dav":
            lost, table = "so nobody sees its calendars and contacts", "dav_accounts"
        else:
            lost = "so nobody sees its mail, and it is not classified and raises no alerts"
            table = "accounts"
        return "Account without an owner", (
            f"The account {account_id} belongs to nobody, {lost}. MailVerdict cannot assign or "
            f"remove it: delete its row from the table {table} in the database, then add the "
            "account again under Settings > Accounts."
        )
    if alert.kind == ENCRYPTION_KEY_MISSING:
        return "Accounts cannot be added through the assistant", (
            "This server has no encryption key, so the assistant cannot keep the passwords "
            "typed into it and adding an account falls back to the form. Set ENCRYPTION_KEY "
            "(security.encryption_key) and restart."
        )
    return None, None
