"""
What can go wrong with a sealed value, one class per cause.

Every class carries SQLAlchemy's DontWrapMixin: an exception raised while a
statement's parameters are being processed is otherwise wrapped in a
StatementError whose message quotes those parameters -- the very text the
column exists to hide -- and whose type says nothing about the cause.
"""

from __future__ import annotations

from sqlalchemy.exc import DontWrapMixin


class SealError(DontWrapMixin, Exception):
    """Base of every sealing failure. Messages name ids and columns, never content."""


class NoKeysBound(SealError):
    """Code touched a sealed column without acting for anybody."""


class PersonLocked(SealError):
    """The person this code acts for has not unlocked the server."""


class ForeignValue(SealError):
    """The value was sealed with a key the bound person does not hold."""


class AccountNotNamed(SealError):
    """A value is to be sealed with an account's key, and the bound person has
    several accounts, so which one has to be said (`keys.sealing_for`)."""


class NotSealed(SealError):
    """The column holds something that is not a sealed value."""


class SealBroken(SealError):
    """The value does not authenticate: altered, or moved from another column."""


class SealedExpression(SealError):
    """A statement asks the database to compare, sort or compute on a sealed column."""
