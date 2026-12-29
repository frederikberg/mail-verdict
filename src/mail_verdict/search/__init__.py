"""
Search over what belongs to a person: one encrypted SQLite file each.

The database cannot search, sort or compare sealed content, so what needs that
is kept again in a file encrypted as a whole with a key derived from the
person's own (`KeyRing.search_file_key`): the words and vectors of their mail,
the people they have written with, how their contacts are grouped. The file is derived and
disposable: lost, damaged or of a replaced key, it is filled again from the
rows, the newest mail first.

- `file.py`: opening a file, its tables, and the positions inside it.
- `fill.py`: every change to a file.
- `rows.py`: reading from the database what a file is filled with.
- `writer.py`: the one loop that writes files, in the writer process.
- `words.py`, `meaning.py`, `people.py`: answering from a file, and
  `lookup.py`, which keeps files open for them in the search processes.
- `client.py`: asking from the web process, and whether the file that answered
  was behind the rows. `mail.py` is the mail search on top of it,
  `contacts.py` what is asked about contacts, `correspondents/index.py` the
  people written with.
"""
