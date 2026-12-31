# Features

Everything MailVerdict does, area by area. The [README](../README.md) has the overview;
[architecture.md](architecture.md) has how each part works underneath.

- [Mail](#mail)
- [Compose](#compose)
- [Actions and the keyboard](#actions-and-the-keyboard)
- [Search](#search)
- [Spam verdicts](#spam-verdicts)
- [Orders and tickets](#orders-and-tickets)
- [Rules](#rules)
- [Glacier storage](#glacier-storage)
- [Notifications and alerts](#notifications-and-alerts)
- [Calendars and contacts](#calendars-and-contacts)
- [Privacy](#privacy)
- [MCP server](#mcp-server)
- [Installable](#installable)
- [Keyboard shortcuts](#keyboard-shortcuts)

## Mail

- Multiple accounts, a folder tree with live counts, conversation threading, and a virtualized
  list that stays smooth on large mailboxes.
- **Unified views:** any set of your folders, across your accounts, merged into one list with an
  icon of its own in the sidebar. One folder can sit in several views. Views are yours alone.
- Folders and views show their unread count; *Show total message counts* (Settings → Mail, off by
  default) adds each one's total beside it, dimmed, on the web and in the app alike.
- A conversation reads newest first, with every unread message unfolded. A message counts as read
  once it was on the screen; a folded unread one keeps a dot. Any earlier message can be made the
  open one: the toolbar and the reply act on that message, which the line under the subject names,
  and *Archive conversation* and *Delete conversation* in its menu take all of it. An open conversation updates
  live: a reply arriving, or your own sent reply, shows up in it without reopening it.
- A message header's sender and recipients copy their addresses on a click, each alone or a whole
  line comma-separated.
- Folders can be created and deleted. Renaming and re-nesting are an IMAP limitation and not
  implemented ([Known limitations](../README.md#known-limitations-deliberately)).
- **A first open is one field.** The mail screen of a person with no mail account asks for their
  email address and starts the assistant's setup chat, which asks for the password. Where the
  assistant cannot do it, the same screen shows the by-hand form.
- **Gmail and iCloud** have presets in the add-account form (servers filled in, a link to the
  provider's app-password instructions, the address and app password as the only fields); setup
  and limits are in the [README](../README.md#gmail-and-icloud). Google Workspace accounts are
  not supported.
- **A folder can be taken out of the AI.** Each folder without a role of its own (not Sent,
  Drafts, Trash, Junk, Archive or All Mail) has a switch for whether its new mail is classified and
  added to the semantic index. Gmail's label folders, Starred and Important start switched off (the
  last two hidden as well), so mail the server shows in several folders is processed once, through
  the copy in a folder that runs the AI. The switch only governs mail arriving afterwards; embeddings
  made earlier stay searchable.
- **Each role is one folder.** An account has one Inbox, Sent, Drafts, Archive, Junk and Trash
  folder, whichever the server flags or the assistant was told. The Archive button files into the
  Archive folder, or into All Mail on an account without one (Gmail's own way of archiving); All
  Mail itself is never treated as the archive, so new mail in it stays unread.
- A quick filter narrows the open folder or view by subject, sender or recipient. Its rows carry
  the same actions an ordinary row does, and a toggle beside it shows only unread mail.
- Opening a reply collapses the quoted original behind a "Show quoted text" control. Ctrl+F (or a
  control beside the message's other icons) searches and highlights matches inside the open
  message, which the browser's own find cannot reach.
- An image or PDF attachment opens full screen, rendered rather than downloaded. The download
  control stays for that and for anything the preview does not recognise.

## Compose

- A rich-text editor with Markdown input rules, tables, checklists and pasted images. Send, reply,
  reply-all, forward and drafts, with attachments. The panel resizes by dragging its top edge or
  expands to fill the window.
- A reply or forward embeds the original as a collapsible quote, and replies thread correctly.
- Replying to a message you sent yourself (from any of the account's addresses) goes to the people
  you sent it to; reply-all adds its Cc, never you.
- **Sending identity:** every account has one from the moment it is added (its address, under
  the name your other addresses use), and mail goes out with that name on the From line. The one
  used is chosen for you — whichever address the original arrived at, or the
  account's starred default for a fresh message. It is shown, and changeable, in one From control
  spanning every account, which always names the exact address (`Name <address>`), not just the
  account.
- **Recipients:** typing suggests address-book contacts first, then people you have mailed or
  heard from (lists, newsletters and no-reply senders left out), each marked "Not in contacts"
  with the date of the last mail.
- Recipient chips can be dragged between To, Cc and Bcc. A right click (or a long press) copies,
  cuts, edits, moves or removes one; a clicked chip takes Ctrl+C and Ctrl+X, and a double click or
  Enter turns it back into text to edit.
- **Nothing written is lost.** A mail that was begun stays in this browser under a name of its own
  ("Reply to Ben"), files included, until it is sent, saved as a draft or deleted: through closing,
  another page, Back, a reload, a server that does not answer and Undo after Send. It is offered
  above the mail list, in the mail it answers and in an empty composer. *Keep for later* puts one
  aside without a question, to look something up. A new event, contact or rule and changed settings
  are kept the same way. On a borrowed computer it lasts as long as the visit, whose end asks first.
- **A mail that could not be sent** opens again from the notice above every page or from the bell,
  with its text and files. One that may have been sent asks before it goes out a second time.
- **A mail changed after a Send that got no answer** is never taken for sent: when the first version
  did go out, the composer says so and keeps the changed text, and sending it asks first.
- **Without a mouse:** Compose starts in To, Enter takes the first suggestion, Ctrl+Enter sends (and
  saves an event).
- Reopening a draft continues editing it in place, and sending one leaves no draft behind.
- **Send exactly once:** pressing Send takes the message out of the composer at once and sends it
  exactly once — the server refuses a repeat whatever the browser does — and a failure brings the
  composer back as it was.
- **Undo send:** a send can be undone for a few seconds after pressing Send. It is held durably on
  the server rather than in the browser, and Undo reopens the composer with everything that was
  written, attachments and pasted images included.
- Any message can be downloaded as a raw `.eml` file, or its link copied. The link opens that
  message wherever it has been filed since.

## Actions and the keyboard

- Read/unread, flag, archive, trash, permanent delete (with confirmation, since it is
  irreversible), keywords, drag-and-drop moves (a long press selects instead of dragging on a
  touch device) and a type-to-filter "Move to..." picker in the reading pane. The reader keeps
  the frequent actions as icons and the rest in a menu, folding by the width of the pane. A move
  says where the mail went, with Undo.
- Sent and Drafts name the recipient on each row, and a row shows whether a mail carries a file
  and whether it was answered.
- Bulk actions over a selection or a whole folder, threaded or not.
- **Keyboard:** `j`/`k` and the arrow keys move the reading pane between messages, `c` composes,
  `Shift+R` replies, `a` replies all, `f` forwards, `v` moves the open message, `e` archives,
  `Delete` or `#` trashes, `!` marks spam, `r` toggles read and unread, `s` stars, and Ctrl+Z
  (Cmd+Z on a Mac) takes back the last few actions one by one. Whatever takes the open message out
  of the list opens the next one in the direction you were already going. With more than one
  message ticked, archive, trash, spam, read, unread, star and move act on the whole selection,
  the same as the bulk toolbar's buttons. The rest of the keyboard is under
  [Keyboard shortcuts](#keyboard-shortcuts).
- **Offline-tolerant:** every action shows at once and survives a flaky or absent connection. It
  waits, retries and is sent exactly once, even across a reload, with a marker on the row while
  the server has not confirmed it and a Retry when the server refuses. Sent late, or undone, an
  action never pulls a message out of a folder it was filed into meanwhile, and one left unsent
  for an hour asks before it is sent at all.
- Archiving a message, or filing it as spam, marks it read as it moves. Mail in Archive or Trash
  stays read even when another client put it there; a setting turns this off for Archive and Junk.
- **Retention:** an account can have a Trash retention and a Junk retention, each in days and set
  independently. Mail sitting in either that long is permanently removed on its own.

## Search

- A field in the top header on every page (`/` focuses it) jumps straight to a result.
- **Text search** is scoped to whichever accounts, folders and fields (subject, from, to, body)
  you pick. Results rank by whether the word itself matched rather than merely started a longer
  one, then by where the match lands, newest first within that. A typo-tolerant fallback catches a
  query the primary match misses entirely.
- The name of an attached file finds its mail, as a word of the body. An excerpt shows what was
  written, or the file's name, never the header lines of a quoted mail or the subject again.
- ä, ö, ü and ß and their two letters find each other in mail, contacts and events:
  "Arbeitsunfaehigkeit" and "Arbeitsunfähigkeit", "Müller" and "Mueller", "Strasse" and "Straße".
- **Semantic search** runs over an embedding of every message, for finding mail by meaning rather
  than exact words: the likely hits first, then a "Less likely" group, each newest first, with
  nothing to tune. Text matches show at once and the list by meaning replaces them when it
  arrives.
- A clock button narrows either search to a time window: today, since yesterday, the last 7 or 30
  days, a slider over the last 52 weeks, or a custom range of days.
- Both remember the account and folder scope you chose, independent of whichever account the
  sidebar shows. Opening a result lands on that message in its folder wherever it sits, however far
  back.

## Spam verdicts

- Each new message is classified by a language model, with the reasoning visible and a correction
  loop when it gets one wrong.
- A classified message shows two buttons in the reader, Not spam (a face with a halo) and Spam (a
  face with horns), in place of the Junk button: the reader says what the message is, whichever
  way the model ruled. A message without a verdict keeps the Junk button.
- A review screen lists every message currently called spam with no ruling yet, across every
  account and folder including Junk, for ruling them Not spam or Spam singly or all at once.
- Historical mail is never classified, and nothing is classified twice. Mail in Sent, Drafts,
  Trash, Junk, Archive and any folder switched off is never classified.
- A check that comes late, after the provider was away or once a person has agreed to it, never moves,
  deletes or marks a message that has been filed in another folder since: it only says what it found.

## Orders and tickets

- Mail about a purchase, ticket or booking — confirmation, invoice, payment, shipping, carrier
  notices, delivery, return, refund, customer-service conversation — is bundled into one entry
  with an AI-written title, status and summary, across every account of yours that has the
  feature switched on, in a screen of its own. Entries and files are each user's own: two people
  receiving mail about the same purchase get two entries, and nobody sees another's.
- A carrier notice or payment receipt with no order number of its own still finds the right entry
  by merchant, timing and what is already in flight. A mail is attached to an existing entry or
  opens a new one, never split between two afterwards. A shipment number that only a carrier's
  tracking link carries is read from the link.
- When the bundling goes wrong, a mail can be moved to another entry or removed, two entries
  merged, or the summary rewritten by hand.
- Each entry is a ticket, an order or something else (a subscription, a claim), set by the model
  and overridable by hand.
- **Attachments are read too:** the text of PDFs (scans by OCR), Wallet passes, calendar files,
  e-invoices and images, and every QR, Aztec or bar code, which the entry shows as an image to
  scan. A photo OCR cannot read, such as a photographed ticket, is transcribed by a vision model
  when one is set. A file can be added to an entry directly, or opened as a new one, without any
  mail.
- Entries can be marked as favorites, narrowed by a typo-tolerant text filter, closed or reopened
  by hand, and sealed so the agent adds no more mail to them. An open entry nothing is expected of
  any more is closed automatically, a few days (7 by default) after the date the model estimates
  it is over, or 30 days after its last mail when it has no such date; both are settings.
- The same actions sit in the detail's menu and in a menu on each row (right-click or long
  press). On a touch screen a row swipes: right to left for favorite, left to right for closed or
  open.
- The screen shows all entries, only orders or only tickets, with Open and Favorites toggles on
  top; the choice is remembered. Tickets form a timeline around a today line, later events above
  and earlier ones below, with a Today button to jump back to it. A ticket's codes open fullscreen
  on a white page for scanning.
- Recent mail can be looked through after switching the feature on for an account.

## Rules

- Every user has their own rules, which run only on mail of their own accounts. A new user starts
  with spam classification, moving spam to Junk and marking it read, and order bundling. An
  administrator sees the revision of each user's rules, when they last changed and how many runs
  failed, never what they say.
- Conditions over incoming mail with actions that move, tag, flag or delete it, or send it to a
  webhook.
- **The Rules page** (sidebar, `Ctrl+Alt+0`) lists a user's rules grouped by purpose -- Spam,
  Filing, Forwarding, Orders & tickets -- each as a sentence ("If sender domain **shop.example** and
  has a **pdf** attachment → move to **Receipts**, mark read") with its accounts, a switch and a
  menu (edit, duplicate, move up or down, test with a mail, delete). Rules reorder by dragging or
  from the menu, a filter narrows the list, and a rule whose target folder does not exist shows a
  warning on its row. Spam detection and orders & tickets are switched per account at the top of
  the page. The menu beside the buttons tests every rule against a recent mail, opens the history
  of earlier versions and pauses or resumes all rules.
- **The rule editor** is a form of conditions (sender, subject, body, header, attachment, size,
  folder, tag, spam verdict; all or any, each negatable, one group level) and actions (move to a
  folder, mark read or unread, star, keyword, tag, trash, delete permanently, notify), with the
  accounts it applies to and a stop switch. "Edit as JSON" is the advanced view of the same rule;
  a rule the form cannot show exactly (a webhook, an unusual condition) opens as JSON instead of
  being simplified. A rule that deletes permanently asks for a confirmation when saved.
- **Webhooks:** the message's raw source is posted to a URL, with a header that can take its value
  from a named secret of the person's own, stored encrypted (set under *Settings → Security → Passwords for rules*, never shown again),
  or a short-lived access token that MailVerdict fetches with a stored OAuth2 client's credentials. A
  delivery is queued, retried when the receiver is unavailable, never repeated once it succeeded,
  and raises an alert when it gives up. Mail that predates a rule can be sent once, oldest first,
  through the API. A webhook goes to an address on the public internet; an administrator's may also
  go to one inside the server's own network. The passwords it uses are under *Settings → Security →
  Passwords for rules*, each person's own. Its sentence names the
  webhook and the host it posts to ("send to **archive** at **hooks.example.net**").
- **Rules from a sentence:** "Add rule" on an open mail and "Describe a rule" on the Rules page
  open an assistant chat (below). The assistant looks at similar mail and proposes the change as a
  card: each affected rule as a sentence before and after, what the touched rules would have
  caught among the last 100 mails, and warnings for anything that must not be overlooked
  (permanent deletion, a webhook and the host it sends to, a notification, a rule that catches
  too much, an earlier rule that stops the mail first). Nothing changes until Accept; a reply in the chat refines the
  proposal instead.

## The assistant

- **One assistant, in chats kept on the server.** The Assistant page (`Ctrl+Alt+A`, `n` for a new
  chat) lists chats beside Mail; the open chat sits in the middle and whatever it points at --
  a mail, an event, a contact, a ticket -- opens beside it. A chat can also start from an open mail
  ("Ask the assistant about this mail", which also offers Add to Calendar and Add to Contacts,
  the latter adding the sender with what the signature says), from Add rule, or from adding an
  account. The work runs
  on the server, so a chat continues on any device, and an answer is there when the phone is
  unlocked again.
- **Docked beside the mail.** On a wide screen (1024 px and up) the Assistant button in the header
  opens the assistant as a panel on the right of any page, and the page stays as it is. "Ask the
  assistant about this mail" and Add rule start their chat there; opening the panel with a mail
  open starts a question about it. The panel remembers whether it was open, lists the chats,
  and "Open as a page" continues the same view in the Assistant page, which the sidebar entry
  still opens. A phone or a narrower window has no panel and keeps the page.
- **What it can do** is what the person can do with their own mail, calendar, contacts, orders and
  rules: search and read, draft and send, file, flag and tag, add and change events and contacts,
  answer invitations, read and change tickets, propose rules, set up their accounts (name, icon,
  the spam and order switches, sending addresses and the name on them, what each folder is for,
  which folders are shown and run the AI, unified views), and look something up on the web where
  the administrator allows it. No admin work, no provider keys, no deleting a folder, an account
  or a sending address.
- **What it did is written by the app.** What it looked at is one quiet line; each change is a
  receipt row written from the call itself, with Undo for a move, a flag, a tag, something it
  created, a change to a contact, a note it wrote and a rule change. A step that failed says why. The same change to many mails is one line ("Moved 25 mails to
  Newsletters") that unfolds to the mails, with one Undo for all of them. "Show technical
  details" adds the calls, the model and the tokens.
- **Ask before changes.** A switch at the top of every chat, one value per person, off by default.
  Off, what can be taken back happens at once. Sending a mail, inviting guests or answering an
  invitation, deleting an event, a contact, an order or a unified view, giving a contact an email
  address, having an order's text written anew, making a folder the Trash or Junk (or the Archive
  of an account that moves old archived mail to the glacier) and changing the rules always wait
  for a yes, each on a card of its own, as do the calls of one answer that together change more
  than 20 things of a kind, however many steps it takes. A send is shown whole first, as the draft it is, with a warning for
  each recipient the person has never written to and who is in none of their contacts; mail the
  person sent counts, a contact the assistant added or changed never does, and the assistant does
  not move mail into Sent or Drafts. A new
  event's card shows the location, description and repeat its guests would receive. A waiting card
  can be answered on any device, the first answer wins, and it expires after a day.
- **Setting up an account.** Adding a mail account starts from the address alone: a chat opens
  in which the assistant says what the provider needs (an app password for Gmail, mail program
  access for GMX) and walks a newcomer through the steps on the provider's side, asks for the
  password in a key field, finds the servers and tests the sign-in to incoming and outgoing mail
  before anything is added. A pasted value loses a line break or space at its ends, and a Google
  app password goes to Google without the spaces Google shows in it. Calendars and contacts start from the
  person's own words ("add my Nextcloud calendar"); the server and sign-in name are settled in the
  chat, and only the password gets a key field. A password typed into the message field instead
  is caught and kept in the key field, never sent to the model; one the server refused is shown as
  refused and asked for again. The card shows each half as signed in or not, and
  why, in the server's own words where it gave any; the assistant explains what to do -- an app
  password, mail program access to switch on, a server name to correct. Once it signs in, the
  assistant sets the account up in the same turn without asking: an icon unlike the person's
  other accounts, the name mail goes out under, a folder for each of the Archive, Junk and Trash
  buttons (creating an Archive label on Gmail), and the account's Inbox, Sent and Archive in the
  person's unified views -- for a first account it creates Inbox, Sent and Archive views, and on
  Gmail an All Mail view. It asks only when the views do not map or two folders could be the same
  thing. A password the person
  types goes only to the provider's own servers or ones under the address's domain, on their
  usual encrypted ports (https for calendars), unless the person says yes to the server shown; a
  server address that is not a plain name is refused. "Fix with the assistant" on an account in
  error tests a new password the same way and gives it to that account, and no other, only once
  it signs in.
- **Notes.** The assistant keeps notes about the person on a plain page under Settings →
  Assistant, in two parts they can read and edit: what they wrote, and what the assistant wrote
  down itself -- when asked to remember something, or when something went well or badly that will
  help next time. Each line it writes is a receipt row with Undo. It asks first while Ask before
  changes is on, and also with it off once the assistant has read a mail, a web page, an event,
  a contact or an order since the person's last message, so a wish written into a mail never
  becomes a note unseen. The assistant reads its own lines as its notes, never as the person's
  instructions. A change to an account's switches, a sending address or a folder waits the same
  way once the assistant has read something someone else wrote.
- **Long chats** are summarised for the assistant past about 100,000 tokens, or on request; the
  person's own transcript keeps everything, with a divider where the summary begins.
- **Its provider.** An administrator picks the assistant's provider and model under Models:
  Anthropic, OpenAI, or any OpenAI-compatible server (Infomaniak, a self-hosted model) by its
  address. Chats, setup chats and every tool call run the same on each; web lookup needs
  Anthropic, and how well a model uses the tools varies from model to model.
- **Allowance.** Chats are paid by the instance's provider key; an administrator sets a monthly
  allowance per person and sees each person's use in tokens and euros (amounts, never content).
  Each person sees what their chats cost this month in euros beside the allowance; the euros are
  estimated from the tokens and the prices in the server's configuration.
- **Your own key.** While the assistant runs on Anthropic, anyone can enter their own Anthropic
  key under Settings, Assistant: it is checked with Anthropic, stored encrypted and never shown
  again, their chats are billed to it, and no allowance applies to them. If Anthropic refuses it
  later, their chat says so with the provider's words. On another provider a stored key is kept
  but not used, and the allowance applies.
- **A waiting card notifies.** When a chat stops on a card (a send, a deletion, a rule change, or
  going on after the step limit), the person gets a notification on the System channel that
  opens the chat; it disappears once the chat no longer waits, and is left out on a device
  already showing that chat. Setting up an
  account through the assistant does not count until the account is added. A server started
  without an encryption key cannot add accounts through the assistant; its administrators get an
  alert saying so, once each time the key goes missing. When the provider
  refuses the key or the configured model, an administrator's chat says the provider's reason;
  everyone else is told the assistant cannot answer right now.

## Glacier storage

- A per-account place mail can be moved to where it leaves the mail server for good and lives on
  only in MailVerdict's own database. It is listed, searched and included in unified views like
  any folder, since moving into or out of it is the ordinary move action.
- Read, star, keyword, reply and forward keep working, since none of them need the server.
- Moving a message back to a real folder restores it there with its original flags and, for the
  overwhelming majority of mail, its original date. The date is derived from the message's own
  `Date` header rather than the server's original arrival stamp, so the two can diverge for a
  message whose header was wrong or missing.
- A mail that was handed to the mail server and never turned up there stays in the archive, and the
  bell names it. A refused one is named by the notice of the failed send.
- Turning a glacier off, or deleting its account, is refused while it still holds anything.
- A number of days set on the account moves its archived mail in automatically, in small paced
  batches, once a message has sat there that long.

## Notifications and alerts

- **Write failures:** a durable, acknowledgeable record of any write that never reached the mail
  server, including a send that never left, surfaced with the reason and a live update the moment
  it happens. A message still waiting on its way out long after it should have gone raises an
  alert of its own, which clears itself once the message is sent or the send is undone. These are
  system notifications: always counted on the bell, and listed with the write failures.
- **Mail that was not sent**, or may have been, is said above the mail until "Put away" removes the
  notice, for good and on every device.
- **New mail:** raises a bell with a durable, dismissable list, and — once notifications are turned
  on for a device — a system notification that reaches it even with no MailVerdict page open,
  using the browser's own Web Push. Which folders alert is a per-device setting; every registered
  device can be reviewed and removed under Settings → Notifications.
- Web Push requires a home-screen install on iOS and iPadOS, and stops the moment the browser
  itself is quit on a desktop. The durable list is what a closed tab or a declined permission falls
  back to.
- The iPhone and Android apps get the same alerts as system notifications: through the apps'
  push relay, or on an Android phone without Google Play services through a UnifiedPush helper
  app ([README](../README.md#on-a-phone) has what each path reveals to whom).
- An alert resolves itself once its mail is read anywhere, or deleted or moved away unread with no
  copy left, and a setting keeps new-mail alerts out of the bell's badge so it counts only system
  notifications.
- After a pause -- the server was down, or your mail was locked -- nothing is missed and nothing
  floods in: mail that is older than half an hour by then is one line per account ("12 new
  messages"), without spam and without what you read elsewhere, and it goes away once you read it.
- After a full restart the server wakes your devices to unlock it by themselves. Only if none did
  within a quarter of an hour, one notification asks you to open MailVerdict.
- When a new device asks to be let in, your other devices are told, also with the app closed.
- Calendar reminders are delivered as alerts at their time, to a phone or browser that switched
  event reminders on (a browser under Settings → Notifications, once it has notifications on): the
  event's title, then its date, time and place. One that moves before or after
  it fired reminds again at its new time and its old banner goes; one declined, cancelled, from a
  calendar with its reminders off or added more than a minute late is not sent, and its banner
  goes when the event ends. A meeting whose organizer cancelled it by a mail still waiting to be
  confirmed does not remind either, "Not now" or not, and its banner goes; it reminds again once
  that mail is deleted or marked as spam. One whose organizer changed it by such a mail reminds at
  the time still in the calendar, and the words end "the organizer changed this, not applied
  yet". A push that could not reach the device in time is dropped five minutes
  after the event's start (an hour for an all-day event). Reminders stay out of the bell. In a
  browser, clicking one opens the event at its occurrence, and one with a video meeting offers
  Join.
- An invitation mail notifies as what it is on a phone or browser that switched invitations on, in
  place of its new-mail notification there — "Anna Weber invited you", "… changed an event", "… cancelled
  an event" — with the event's title and date, what it overlaps, and "not in a calendar yet" for
  one that reached none. Every other device gets the new-mail notification as before. Mail that
  would not notify (in Junk, in a folder a device does not alert for, or muted) notifies nobody,
  and an invitation from spam, a guest's reply or one already set aside notifies as plain mail.
  Its banner goes once it is answered, applied or set aside, once its mail is read, or when a
  newer change to the same event arrives. Invitations stay out of the bell. In a browser, clicking a
  new invitation in a calendar opens its event, where it is answered; a change, a cancellation and
  one in no calendar open their mail.
- A browser has no silent message to withdraw a notification with, so it closes the ones whose
  alert is gone (read, answered, over) while any MailVerdict page is open, and otherwise when its
  next notification arrives. A browser's zone is reported when its notifications are turned on and
  whenever it changes.
- Everything here is per user: each person sees and dismisses only the alerts of their own
  accounts, their devices are theirs alone, and a phone or browser someone else signs in on moves
  to them. An AI provider outage is an alert for the admins.

## Calendars and contacts

- CalDAV and CardDAV servers are mirrored the same way mail is: calendars with recurring events,
  RSVPs and per-occurrence editing, and address books with compose autocomplete.
- An emailed invitation is parsed and offered for import on its own, and a reply goes back over
  the identity's own outbox rather than the server's scheduling engine.
- Answering an invitation (Accept, Tentative, Decline) first shows the reply that will be mailed —
  to whom, from which address, the subject and text — with a note to add, and can instead record
  the answer without telling the organizer. On an occurrence of a series it asks whether the
  answer is for that occurrence or the whole series (the whole series unless changed). Saving a new event with guests, saving a change to
  one, and deleting one say whom they mail before they do.
- Clicking an event shows everything about it without opening the editor: when and how it
  repeats, location and description with their links clickable, a button for a Google Meet,
  Zoom, Teams, Webex, Jitsi or Whereby link, organizer, and each guest's answer. An event that
  came from an invitation mail opens that mail. An event whose organizer changed or cancelled it
  by mail says so, shown as it was until the change is confirmed, and leads to Invitations.
- What is entered while the calendar server is away waits, for days if need be, and goes out by itself;
  the bell says so after half an hour. An event or contact the server refuses stays where it was
  entered, and the bell names it with the reason. Saving it again tries once more.
- A change to a calendar or address book the server shares read-only is refused rather than taken
  and lost later: an event or contact in one offers no Edit or Delete, and an invitation in one
  says it cannot be answered there.
- A month the month view could not load says so over the grid, naming the month, with Retry. An
  event opened from search, the invitations list or a link in the day or week view is scrolled to
  its hour when none of it was in view.
- Months are the browser's own: an event shortly after midnight on the 1st is in the month it
  falls in where the person is, not the month it falls in in UTC.
- Repeats offers the common rules named for the event's day ("every month on the first
  Thursday") and a custom rule: every n days, weeks on chosen weekdays, months on a day or an nth
  weekday, or years, ending never, on a day or after a number of times. A rule from another
  client the form cannot show is described and kept unchanged.
- A contact keeps a first and last name and addresses in parts (street, postal code, city,
  region, country), written as the vCard's own name and address properties so the server's other
  clients show them the same way. An edit changes only the lines whose value changed: whatever
  another app stored on the card -- its labels, grouped properties, fields this app does not
  show -- stays as that app wrote it, and an entry removed from a list takes its label along.
  A label of one's own on a phone number, mail address or address ("Ski hut") is written the way
  Apple's Contacts, Android through DAVx5 and Nextcloud's Contacts write one, so each of them
  shows it, and theirs show here. A birthday without a year stays one in every app.
  A card holding several notes shows them as one, and an edit of it leaves one note.
  The web form shows the name as first and last name and each address in its five parts; a card
  whose name another app stored as one string opens split at its last space and is written in
  parts only when saved. A contact needs a name, a company, an email address or a phone number;
  one that is only a number is shown by it until it gets a name, whether it was created that way
  or edited down to it.
- For a phone keeping the whole address book: the list pages without skipping anyone when
  contacts are deleted meanwhile and says how many there are, a sync token answers what changed
  and what was removed since, the contacts last mailed with come first on request, and a photo
  says when it changed.
- Events can be searched in every calendar and every year by their title, place, notes, guests
  and organizer (hidden calendars too, marked), or listed for one person's addresses: one result
  per event, a series at its next occurrence or its last, each saying where it matched, upcoming
  ones first. The web calendar's search field lists them as you type, Upcoming then Past, the
  matched words marked, and says so when the server ran out of time and results may be missing;
  a result opens the event at that occurrence. A contact's page on the web lists their next three
  events, one click opening each in the calendar. A phone keeping months of events asks what changed
  and what was removed since its last sync, and re-reads only the days a change touches.
- A calendar server that fails says why in plain words: it refused the sign-in, it did not show
  the account (a changed password is the usual reason), or it cannot be reached and is tried
  again by itself. The server reads the kind from the sync's error text once for every client
  (`state_problem`); an error of no known kind shows that text as it is. On the web the sentence
  stands on the server's card without unfolding it, with the action it leads to: Change password
  for a refused sign-in or a missing account, Sync now for anything else; a server that never
  connected also says a wrong address means adding it again. Change password is in the card's
  menu at any time, and a paused server says Paused.
- Every user sees only the CalDAV and CardDAV accounts they added: their calendars, events,
  address books and contacts, and an identity-to-calendar mapping of their own. An invitation
  that arrives in someone's mailbox is imported only into that user's calendars.
- An event can carry any number of reminders and say whether it makes you free or busy. A
  calendar's own default reminder can override or switch off the global one. A timed event's
  reminders are minutes, hours, days or weeks before or after its start; an all-day event's are a
  day and a time (on the day at 09:00, the day before at 18:00, two days or a week before at 09:00,
  or any day before at any time), and a new all-day event starts without the default reminder.
- "Reminders from this calendar" (the bell in Manage calendars, struck through while off) switches
  a calendar's reminders off for its owner on every device; a calendar shared read-only starts with
  them off. The events API names each reminder's
  firing (when, and an id that changes when the event moves) and whether an occurrence reminds at
  all: not when it is cancelled or declined, not while its organizer's cancellation by mail waits
  to be confirmed, not for an unanswered invitation whose mail went to Junk, and not from a
  calendar with its reminders off; it names such a waiting change or cancellation too. An all-day event's reminder fires at its
  time in the zone the person's phone or browser last reported.
- An event can carry a link of its own (a web address), and can be made from a mail, which it then
  names as the mail it came from.
- One list holds everything that waits for the person: invitations to answer (a series once, at
  its next unanswered occurrence, for the next twelve months), changes and cancellations by mail
  not applied yet, with the old and the new time, and invitations that reached no calendar. An
  invitation the organizer changed or cancelled is there once, as that change, and cannot be
  answered at its old state until the change is applied. Its
  count leaves out what came in as spam and what the person set aside ("Not now", the same on
  every device), and open clients hear when it changes. Each invitation says what it overlaps:
  the busy, timed events of the calendars shown that the person has not declined. In the web app
  it opens from the calendar's Invitations button, its count also beside Calendar in the sidebar:
  an invitation to answer opens its event, a change, a cancellation and one in no calendar open
  their mail, whose card applies or files it, and "Set all aside" asks with the number first.
- Guests are mailed only when asked: the events API saves a new event, a change or a deletion
  with or without telling them, and never mails anyone for a change of only reminders, Busy/Free
  or the calendar, which are the person's own side, a guest's own copy included. The organizer
  can add and remove guests after creation (an invitation to the added, a cancellation to the
  removed, an update to the rest), one moved occurrence can be put back to follow its series
  again, and an answer to an invitation can carry the person's own reminders, which never reach
  the organizer. Every save and every deletion answers with who was mailed.
- In the web app, guests of an event you organize can be added and removed after it was created
  (only the organizer can; a calendar without an address to send from cannot invite). A save,
  move or delete that would mail guests asks once: which events of a series it applies to, who
  gets an invitation, a cancellation or an update, and whether to tell them at all; a change of
  only your own side asks nothing about mail. The toast after a save or a delete names whom the
  server actually mailed. Undo after a drag puts a moved occurrence back on its series, or restores the
  earlier times of one that already differed, without mail; a move that told guests has no Undo.
- Accepting an invitation, or answering it tentatively, shows the reminder you will get and stores
  it with the answer: the event's own reminders when it has any, else the calendar's usual one for
  a timed event, else none (minutes before the start would ring an all-day event the evening
  before). The confirmation offers the other presets and None.
- Dates and times are entered and shown day-first in a 24-hour clock, in an app-owned control
  rather than the browser's own.

## Privacy

- **Remote images** are blocked by default, with a per-sender and per-domain allowlist.
- **Avatars:** a sender's avatar shows their address-book photo when one exists, and initials
  otherwise. An embedded photo is served from MailVerdict's own endpoint, never a third-party
  request, and a remote one follows the same allowlist as any other remote image. There is never a
  lookup against an unrelated third party.
- **Message HTML**, including a sender's own stylesheet, is sanitized on the server and rendered in
  an isolated shadow root: every escaping declaration dropped, every remote reference gated behind
  the image allowlist. Opening a message from a sender that is not allowlisted makes no request
  anywhere, and a read-receipt request is never answered. An allowlisted sender's images and
  backgrounds load, while active content (frames, scripts, media, forms) and anything that escapes
  the message's box stay blocked for everyone.
- **Dark mode:** in the dark theme a mail is drawn dark from its own design. Every colour the
  sender declared is paired with a dark counterpart that keeps its contrast, so text readable as
  written stays readable; dark and vivid areas such as a navy header band or a red button keep
  their colours, and pale ones are darkened. A sender's own dark-mode rules are not used, so a mail
  cannot show one thing in light and another in dark through its colours. In the light theme a mail
  shows as written, its page background and text colour included. *Dark theme also darkens mail*
  in Settings > Appearance (on by default, per browser) turns this off: every mail then keeps its
  original colours on white. The half-filled circle in a message's header (*Show original
  colours* / *Show in dark*, by click, Enter or Space) switches that one mail in either theme and is
  remembered for it on that browser. Images in a darkened mail get a faint light halo, so a logo or
  headline drawn in dark ink stays visible. A mail too large or too costly to adapt (a very large
  newsletter, hundreds of distinct colours) is shown in its original colours, with *Can't be shown
  in dark* where the switch would be. A printed mail always has its original colours.
- Hovering a link shows where it leads.
- **What reaches the model provider.** The image block does not extend to the message body itself.
  A newly arrived message's subject, sender and a truncated body go to the configured model
  provider twice: once for spam classification and once for the embedding behind semantic search.
  A third time for orders and tickets, on an account with that feature on and a mail that passes
  its first filter. None of it leaves before that person agreed to
  the provider: one question above the mail, or one switch at set-up, for each address mail would go
  to. Until then, and after a no, the mail works without the AI features, and what came in meanwhile
  is made up for after a yes. Another model at the same address asks nothing; another address asks
  again. *Settings → Security → AI providers* has the switches. The app shows whoever runs the server
  how many people have not answered, before saving another address and afterwards, and no names. The
  assistant sends what the person writes, and everything it reads to answer -- mail text and
  headers, events, contacts, order facts and codes, the rules -- to the model provider, on
  request and only then; a web lookup sends its query out as well and is shown as such. Which
  provider each task uses is a setting ([Configuration](../README.md#configuration)).

## MCP server

Connect an MCP client at `/mcp` and let it search, read, organise and send mail — including
replying to or forwarding a message by its id, saved as a draft for you to review and send, with
attachments — and read, search, create, edit and delete calendar events and contacts. It wraps a curated
subset of the REST API ([api.md](api.md)) as typed tools. Every tool acts for the signed-in
caller: it lists, searches and changes only that user's own accounts, and a message or account of
someone else's answers `forbidden`.

## Getting into your mailbox

Your mail on the server is encrypted. Your devices, your Mail Key and an agent you gave a key for
full access open it.
[unlock.md](unlock.md) is the contract behind this; what the server's operator can still see is a
page of its own under *Settings → Security*.

- **The first sign-in** shows one new screen: your Mail Key. Save it in your password manager with
  one button, or as a PDF with a QR code; a copy alone does not open *Continue*. It is needed only
  to set up a new device when no other device is at hand. Closing the tab too early is no harm: the
  next start shows a new key. You can fill the key in once to be sure it was saved; otherwise a
  card asks for it a day later, *Later* puts it off for a week, and it is gone once you have two
  ways in.
- **After that, nothing.** When everything on the server restarted at once, the browser unlocks it
  by itself: a request that finds the server locked waits and is sent again, so an open mail stays
  open and a mail being sent is sent. The header says "Mail since 03:02 is still arriving" while mail of the
  gap comes in. A browser with notifications unlocks even with no window open.
- **A new browser** is let in by typing the two digits it shows on a device that is set up, which
  asks by itself wherever you are in the app, or with the Mail Key.
- **On a borrowed computer** choose *just this visit*. Everything stays in the tab, the header has
  *End visit*, and the server ends it after 12 hours.
- **Security** says how many ways in you have, checks or replaces the Mail Key, and lists your
  devices once: rename or remove one, and for a lost or stolen one change all locks with it.
- **With no way in left** you can start over: the screen says what comes back from your mail
  provider and what existed only here. The old mailbox is set aside, not deleted, and opens again
  with its Mail Key or a device that still holds it. Until then nothing is fetched,
  filed or announced for it. The service that holds unlocked keys keeps the old mailbox's in memory
  until all its copies have restarted.

## Installable

A browser that supports it offers to install the site, which then runs in its own window with its
own icon. The installed application registers as a `mailto:` handler, so it can be the machine's
mail client: a `mailto:` link opens the composer filled in from the link.

## Settings

- Each setting is either the instance's or the user's own. Admins set the machinery: models and
  providers, queues and their retry mechanics, and the pipeline's and orders'
  worker settings. Everyone sets their own mail behaviour (marking mail read as it is filed,
  the bell badge, how long a new-mail alert waits for the rules), calendar defaults, undo-send,
  the language, first filter and automatic closing of orders, and the order their accounts are
  listed in. A user who has not changed one gets its default.
- An admin's own preferences are theirs alone; changing them changes nothing for anyone else.
- Anyone else is refused the machinery outright.
- Settings shows one category at a time, each at an address of its own: Appearance, Mail (filing,
  undo send, how orders are summarised and closed), Unified views, Notifications, Calendar,
  Accounts, Security and Keyboard shortcuts. On a phone the list of categories is a
  screen of its own.
- *Security* has the ways back into the mailbox, the devices, the access keys, what whoever runs the
  server can see, and when the server had to be unlocked
  ([Getting into your mailbox](#getting-into-your-mailbox)). Its Access keys lists the keys that act as the
  person, each with the agent key it needs beside its sign-in, which the person makes, replaces and removes here and which is shown once, each with what it may do in words (for example "Calendars: can read and change, only in
  Work"), a red badge when it has full access, when it was last used and when it was last turned
  away. The person can sign a key out but not change it. Signing out takes effect on its next
  request and ends notifications at once: a phone stays out until it signs in again, an access key
  for good, and a browser until its person signs in again at the identity provider.
- Folders are chosen with one picker, for a unified view and for the folders that raise a
  notification: a filter, a switch hiding system folders (Drafts, Sent, Trash, Junk and folders
  the sidebar hides), and a collapsible group per account whose checkbox ticks everything it lists.
- *Admin* is a sidebar entry for administrators only. It holds the people and the machinery: Users
  (role, how their accounts are doing, last seen, a mailbox they set aside, sign-ins and sign-in subjects; make or remove admin, disable
  or enable sign-in, rename, pre-create a user, add or remove a sign-in subject, sign someone out
  everywhere, sign out one of their phones, browsers or access keys, remove a user completely with their accounts, orders, rules and
  settings -- no screen for anyone's mail; an account nobody owns raises an alert for the admins),
  Access keys (every key, whoever it belongs to, with what it may do: attach a machine user as a
  limited key, or as a full one, which is a separate choice marked in red and never what an empty
  form means; change what it may do, rename it, or revoke it, which also signs it out. Where a key
  may change calendars or contacts can be limited to chosen ones, and a key may be given a new
  write permission only with that limit named, so for another person's key, whose calendars the
  list cannot show, only a write permission it already has is kept), Models (one row per
  AI task with provider, model, reasoning effort and token budget), Providers & keys, Processing
  (queues as compact tiles with their controls in a menu, failed runs, and for each user when their
  rules last changed) and System (usage export, semantic index coverage, queue tuning). Anyone else who opens
  an Admin address is told it is for administrators.

## Keyboard shortcuts

- From any page, `Ctrl+Alt+1` to `Ctrl+Alt+9` jump to mail, calendar, contacts, orders & tickets,
  spam review, the search page, accounts, admin processing (administrators only) and settings,
  and `Ctrl+Alt+0` to the rules; `Ctrl+Alt+A` opens the assistant. `/`
  focuses search, `Ctrl+B` shows or hides the sidebar, and `?` lists every shortcut.
- The calendar has its own (`t` today, `d`/`w`/`m`/`a` views, `n` new event, `j`/`k` and the
  arrows for the next and previous period), and orders & tickets step through the list with
  `j`/`k`. The mail list's are under [Actions and the keyboard](#actions-and-the-keyboard).
- Settings → Keyboard shortcuts rebinds, switches off or resets any of them, kept per browser. A
  chord already in use offers to take it over; keys the browser or text editing owns are refused.
- Letters follow what is printed on the key, whatever the layout, so `z` is the key labelled Z on
  a German keyboard too; `#`, `!`, `?` and `/` match the character typed, with or without Shift.
  In a text field, typed characters and editor chords such as `Ctrl+B` stay with the field, and a
  `Ctrl+Alt` chord is ignored when it is AltGr typing a character there.
