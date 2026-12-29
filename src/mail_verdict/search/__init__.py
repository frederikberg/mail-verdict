"""
Search over a person's mail: one encrypted SQLite file per person.

The database cannot search sealed content, so what is searched is kept again,
in a file encrypted as a whole with a key derived from the person's own
(`KeyRing.search_file_key`). The file is derived and disposable: lost, or left
behind when all locks were changed, it is filled again from the rows.

- `file.py`: opening a file, its tables, and the positions inside it.
- `writer.py`: the one place that writes files, in the writer process: new
  mail from the journal, and old mail newest first until all is there.
- `lookup.py`: answering a question, in the search processes.
"""
