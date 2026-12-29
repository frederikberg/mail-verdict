"""
Everything this server does without being asked, and whose keys it does it with.

Work belongs to a person. Whatever runs it here opens that person's scope
around it, leaves out people who are locked -- spending no attempt and writing
nothing -- and starts at once when their keys arrive. Work never does this
itself:

- `people.py`: `opened`, the one place background work opens a scope and meets
  a locked person; `PersonTimer`, a periodic job run once per person.
- `journal.py`: `JournalReader`, a reader of what PostIMAP changed, with a
  cursor of its own, which neither a restart nor a locked stretch makes miss
  anything.
- `queue/worker_loop.py`: the loop queue workers run; claims only work of
  people who are unlocked.
- `registry.py`: how an area plugs these in. A package has a module
  `background.py` with `register(background)`; nothing else lists it.

`processes/` says in which process each runs.
"""
