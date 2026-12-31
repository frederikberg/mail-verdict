"""
The processes one server runs as, all in one container.

- `web`: answers requests and runs most background work. It starts the others,
  starts them again when they end, and takes them down with it.
- `search`, twice: answers searches from people's search files, read-only, so
  that a long search never holds up a list. `search.py` has the asking side.
- `writer`, at the lowest priority: the only writer of all search files.

Each opens content with keys of its own from the keeper (`seal/keeper.py`), so
each has a `keeper.recipient_ports` entry. What an area runs, and in which of
them, it says in its `background.py`.

`runtime.py` sets up what they share, `child.py` is what the started ones run
and `children.py` keeps them running.
"""

SEARCH_PROCESSES = 2

# How long a started process has to end before it is killed.
STOP_GRACE_SECONDS = 8.0
