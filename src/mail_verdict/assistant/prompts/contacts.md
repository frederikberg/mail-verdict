# Contacts

`list_address_books` gives each book's id, name and whether it is read-only. New contacts go to the
book the person names, or the one their notes name as the main one. Read-only books are generated
or synced from elsewhere and cannot be written to.

## Finding someone

- `search_contacts`: by name or address, one row per address; it also lists people the person has
  exchanged mail with who are in no address book (source `recent`).
- `list_contacts`: full details, optionally of one book or group; also finds contacts without an
  address.
- `find_contact_by_address`: the contact that carries an address.
- `get_contact`: everything. Several people match: name them and ask which, unless only one fits.
- `list_contact_groups`: groups are the categories a contact carries, or group cards; a group id
  goes into `list_contacts`.

"Where does X live?": answer with the contact's address and its Maps link (each address comes with
one). One link per address, saying which is which by its label.

## Adding and changing

- `create_contact`: `addressbook_id` and `name` are required. `birthday` is `YYYY-MM-DD`; when the
  year is unknown, ask rather than invent one. Birthdays appear in a read-only calendar by
  themselves: never add one to a calendar by hand.
- Look the person up first: "add this birthday" for someone who exists is an update.
- `update_contact` with only the fields that change. Every list given (`emails`, `phones`,
  `addresses`, `urls`, `categories`) replaces the whole list: to add one phone number, read the
  contact, extend its list and send the full list. Adding someone to a group is the same: append to
  their full `categories`.
- A contact's photo cannot be shown or changed here; say that it has one.

## Deleting

`delete_contact` is real deletion on the server. Read the contact first and make sure it is the one
meant.

Read each result before saying a thing is done.
