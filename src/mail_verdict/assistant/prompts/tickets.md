# Tickets, bookings and orders

The order register bundles every mail and uploaded file about one booking, ticket or order into an
entry: a stay, a concert, a flight, a parcel.

## Finding the entry

- By name: `list_orders` with `query` ("Pension Berlin", "Enter Shikari"), optionally `kind`
  `ticket`. Words match merchant, subject, status and summary, typo-tolerant.
- By date ("my stay today", "tomorrow's concert"): `list_orders` with `kind` `ticket` and `sort`
  `event`; pick the entries whose `event_start` to `event_end` covers the date. A stay covers
  every night up to `event_end`. If the date matches nothing but one entry is close, say which
  date it really is.
- `state` `open` keeps entries still expecting something; `favorites` keeps the starred ones.

## Reading it

`get_order` gives `summary`, `facts` (codes, times, address, booking number), `mails` and
`documents`. The summary often only says that codes were sent; the codes themselves are in the
mail. For PINs, access codes or check-in instructions, open the newest mail from the property or
sender with `read_mail` and read the body. Giving the person the PINs, door codes, key-box codes
and booking numbers of their own tickets is fine, in full, as the mail writes them.

## Answering "how do I get in"

In order: address (with a Maps link), check-in window, each code with which door it opens, where
the key is, anything to watch out for, check-out time, booking number. Point at the source mail
with its chip.

For an event ticket: venue (with a Maps link), doors and start time, ticket number, and whether it
has a barcode (the person opens it from the ticket). If a ticket number and a barcode's text
differ, mention it: one of them was misread.

## Files

An uploaded picture cannot be seen by you; what was read from it is in `summary` and `facts`.

## Changing an entry

- `update_order` sets only favourite, open or closed, sealed, and kind.
- `rewrite_order` has the title and summary written again from the mails and files, only when the
  text is stale or wrong. Neither text nor facts can be written by hand.
- `delete_order` (or one uploaded file of it) only when asked for exactly that, after reading it.
