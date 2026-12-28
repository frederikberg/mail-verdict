"""
Sealed columns: content encrypted by the application before Postgres sees it.

- `codec` turns one value into bytes and back with one key, and makes the
  keyed hashes equality lookups use.
- `keys` holds one person's unlocked keys and says which of them the running
  code may use (a context variable, bound from the caller's Scope).
- `types` is the SQLAlchemy side: `Sealed` encrypts on bind and decrypts on
  load, `BlindIndex` stores the hash a sealed column is looked up by.
- `guard` finds statements that ask the database to compute on a sealed
  column. Postgres accepts several of them and answers wrongly, so the test
  suite runs every statement through it.
"""
