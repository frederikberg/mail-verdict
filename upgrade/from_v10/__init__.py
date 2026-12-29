"""
Carries an installation of MailVerdict 10.9 with PostIMAP 1.13 into the
database of version 11 with PostIMAP 2, where everything a person would
recognise as theirs is encrypted with keys of that person.

The old database is only read. Rows keep their ids, so the mail server is not
asked for anything again and nothing is handled as new. docs/upgrading.md has
the steps; `python -m upgrade.from_v10 --help` the commands.

- `settings`: where both databases are and the keys that open the old one
- `source`: reading the old database
- `people`: keys for everybody, and who holds them afterwards
- `plan`: what happens to every table of the old schema
- `shapes`: how a row of the old schema becomes one of the new
- `copying`: the copy itself, which can be stopped and started again
- `check`: a comparison of both sides that shares nothing with the copy
"""
