"""
The leak gate: nothing a person's mail holds is readable outside the server's
memory. `tests/pg/test_leak_gate_pg.py` runs it, `docs/development.md` says
what to do when it is red.

- `marks.py`: the words planted as content, and finding one again in any form
- `rows.py`: a row in every table, a mark in every sealed column
- `calls.py`: every route and every tool, a mark in every text it takes
- `places.py`: where to look afterwards
- `allowed.py`: which readable columns can hold free text at all, reviewed
- `server_hook/`: loaded into the server's processes; keeps files the server
  deletes, and opens holes on purpose for the test of the gate itself
"""
