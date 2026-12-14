"""Every account can send as its own sign-in address.

An account created before addresses became identities has the identities its
owner added by hand, and none for the address it signs in with, so the From
menus offered it only while the account had no identities at all. This adds
that address to every account lacking it, as a non-default identity: the
default and everything already sent stay as they are. The address is the
outgoing sign-in name where that is an address, else the incoming one; a
login that is not an address gets nothing. The name on it is the one the
account's default identity uses, else the one the owner's identities use
most, else the owner's own name where it reads like a person's
(accounts/provision.py's rule for a new account).

Revision ID: 0065_own_address_identity
Revises: 0064_all_mail_role
"""

from __future__ import annotations

from alembic import op

revision: str = "0065_own_address_identity"
down_revision: str | None = "0064_all_mail_role"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute(
        """
        INSERT INTO identities (id, account_id, email, display_name, is_default)
        SELECT gen_random_uuid(), own.account_id, own.email,
               coalesce(
                   (SELECT d.display_name FROM identities d
                    WHERE d.account_id = own.account_id AND d.is_default
                      AND d.display_name IS NOT NULL),
                   (SELECT i.display_name FROM identities i
                    JOIN account_owners o2 ON o2.account_id = i.account_id
                    WHERE o2.user_id = own.user_id AND i.display_name IS NOT NULL
                      AND btrim(i.display_name) <> ''
                    GROUP BY i.display_name
                    ORDER BY count(*) DESC, min(i.created_at)
                    LIMIT 1),
                   CASE WHEN own.user_name ~ '^\\S+\\s+\\S' AND own.user_name !~ '@'
                        THEN btrim(own.user_name) END
               ),
               false
        FROM (
            SELECT a.id AS account_id, o.user_id, u.display_name AS user_name,
                   btrim(CASE WHEN a.smtp_user LIKE '%@%' THEN a.smtp_user
                              ELSE a.imap_user END) AS email
            FROM accounts a
            LEFT JOIN account_owners o ON o.account_id = a.id
            LEFT JOIN users u ON u.id = o.user_id
            WHERE a.smtp_user LIKE '%@%' OR a.imap_user LIKE '%@%'
        ) own
        WHERE NOT EXISTS (
            SELECT 1 FROM identities x
            WHERE x.account_id = own.account_id AND lower(x.email) = lower(own.email)
        )
        """
    )


def downgrade() -> None:
    # The added identities cannot be told from ones a person added afterwards.
    pass
