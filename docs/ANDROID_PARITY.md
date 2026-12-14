# Android parity

[mail-verdict-android](https://github.com/frederikberg/mail-verdict-android) is a native Android
client for this server. Like the iPhone app ([IOS_PARITY.md](IOS_PARITY.md)) it mirrors two things
this repository owns: the API contract (the Kotlin models are checked against
[`api-contract/`](api-contract/)) and the web UI's behaviour, which is the reference for what the
app does. Nothing regenerates the Kotlin side. This file is how a change here reaches a decision
about the Android app without anyone reading its code first.

It lives in the tracked tree so it is present in every checkout and every worktree, at the moment
someone is editing one of the files it names.

## Does this concern Android

Answer in order, stop at the first match.

- Did the change touch any of these? **No** → stop, nothing below applies.
  - `src/mail_verdict/api/schemas.py`
  - a route in `src/mail_verdict/api/*.py`
  - `docs/api-contract/*`
  - `SSE_EVENT_TYPES` or an SSE payload
  - `src/mail_verdict/push/envelope.py`, or a Web Push message `src/mail_verdict/push/send.py` builds
  - a `settings/defaults.py` key the app exposes
  - a screen flow under `ui/src/app/` or `ui/src/components/` in the areas the app covers
- Look the area up in the table below. **Absent from the table, or marked `n/a`** → stop, it was
  already decided this stays web-only.
- **Marked `ported` or `partial`** → port it now in the app's `:kit` module, which builds and
  tests without a device, or, when it needs a screen or an Android framework, name it in the
  app's own backlog.

**One exception to the deferral above, always**: a field, an enum case or a model property is
never deferred. It costs minutes and compiles anywhere; clients drift because these get deferred
anyway. Only a screen flow, or something needing a device to verify, belongs in a backlog.

The app receives notifications two ways, and a change to push reaches both: Google's push service
through the push relay (the sealed envelope of `push/envelope.py`, the same one the iPhone app
opens), or, without Google services, a UnifiedPush helper app that delivers this server's Web Push
messages. The second path is a `webpush` row in `push_subscriptions`, the same transport as a
browser; the app parses the message as `{title, body, url, tag}`, so a new message type on that
transport needs the app to learn it before the server sends it.

## Status vocabulary

- **ported** — the app has this, verified against the current shape.
- **partial** — the app has some of this; the gap is named in the row.
- **absent** — the app should have this and does not yet.
- **n/a** — the app will never have this. A route existing is not itself a reason to port it.

## Verifying a row is still current

Every row names a `Synced at` sha — the commit of this repository its status was last checked
against. Check it with:

```bash
git log <synced-at-sha>..origin/main -- <anchor paths>
```

Nothing printed means the row is current. Commits printed name what to re-check; update the row's
status and sha once resolved.

## Parity table

Web anchors are relative to `ui/src/`.

| Area | Anchor | Status | Synced at | Notes |
|---|---|---|---|---|
| Composer and outbox | `components/mail/compose-form.tsx`, `components/mail/reply-box.tsx`, `components/mail/draft-editor.tsx`, `components/mail/undo-send-banner.tsx`, `components/contacts/recipient-field.tsx`, `lib/reply.ts` | ported | `v10.1.0` | Rich-text editor with the web toolbar's formats plus lists, quotes and links; an image pasted or sent by the keyboard goes into the body and is sent inline; a reopened draft keeps its formatting and its attachments. A reopened draft reads the quote with `keep_inline_images` and turns the attachments its body names by `content_id` back into inline images. |
| Alerts, System tab, read-sync | `components/layout/notification-bell.tsx`, `hooks/use-alerts.ts`, `src/mail_verdict/push/send.py`, `src/mail_verdict/push/relay.py` | partial | `7eab01e` | The System tab lists PostIMAP write failures. Mail read elsewhere is withdrawn from the notifications the phone shows when it resumes and on live events; through the relay a silent `background` push wakes it to do the same. The `read-sync` Web Push message (`{"type": "read-sync", "resolved": [alert ids]}`) goes only to a `webpush` row registered with `read_sync: true`; the app sets it on its helper-app registration, and withdraws the named notifications without showing one. A new alert `kind`, `assistant_waiting`, is the user's own while one of their assistant chats waits for an answer: its `url` is `/assistant?chat=<chat id>`, so a tap on its push opens that chat (a route parsed from the url), and the app leaves the banner out while that chat is on screen. It is dismissed once the chat stops waiting and listed in a later push's `resolved` like read mail, so the banner is withdrawn. Acknowledging a failed write now sends the silent read-sync push too. The tap route and the on-screen suppression are not yet in the app. |
| Accounts, identities, rules, sign-ins | `components/accounts/`, `components/rules/`, `components/settings/categories/sign-ins.tsx`, `lib/account-presets.ts`, `lib/rule-summary.ts` | partial | `v10.1.0` | Accounts with the Gmail and iCloud presets, sending identities, rules as sentences in the web's groups (switch, move, delete, folder warnings, pause all, history), per-account spam and orders switches, the person's own settings, and their sign-ins with revoke. The rule form editor is not listed as part of this port. `PUT /api/pipeline` without `stages` keeps the current rules, so Pause all and Resume need only `enabled` and `base_revision`. Add account with the assistant is the address alone; the form stays as Enter the server settings myself. A Gmail account's All Mail arrives with `special_use` `all` rather than `archive`, under its `display_name`, and Gmail's Starred, Important and `[Gmail]` with `is_visible: false`; the app shows `all` under its display name, as no Archive folder and with no AI switch. Every account added since this server version has a default identity from the start, and a send carries its display name on the From line. |
| First open | `app/page.tsx`, `components/assistant/add-account.tsx` (`first`) | ported | `bdf3dc60` | With no mail account (`GET /accounts` empty) the overview is one field, Your email address, and Continue opens the `setup_mail` chat, sharing its field with the setup screen; where the assistant cannot set accounts up, an Add your mail account button opens the by-hand form. Settings stays in the top bar. |
| Assistant | `src/mail_verdict/api/assistant.py`, `src/mail_verdict/api/assistant_schemas.py`, `src/mail_verdict/assistant/`, `docs/api-contract/sse-payloads.json`; web `app/assistant/`, `components/assistant/` | partial | `v10.1.0` | Chats with the assistant: the list with the waiting badge on Mailboxes, a chat as items of every kind with an unknown kind drawn from `fallback_text`, restricted Markdown with chips in place, answering waiting items through the one answer route (ticked rows, chosen sender, Edit into the composer), receipts with Undo (a send's Undo only until `undo_until`), Undo send, secrets in masked fields, the five `assistant.*` events with `since_version` catch-up, a chat's title following the server, Ask before changes and Show technical details as user settings, the notes page. Event and contact chips open read-only sheets from `GET /calendar/events/{id}` and `GET /contacts/{id}`; order chips open the order. Ask about this mail (intent `ask`), Describe a rule, Add account and Fix with the assistant on an account in error open chats with the `mail`, `rule`, `setup_mail` and `fix_account` starters; where `setup_unavailable` is set Add account opens the account form with its `text`. An Assistant row in Settings. Files in chat messages: images and PDFs the server lists, refused when picked by kind and size, uploaded on send and named in `attachment_ids`; a draft chat is created without text first; a file in a sent message opens. Add account sends `setup_mail` with the address alone and the assistant starts; calendars and contacts open a `setup_dav` chat from the person's words. A `refused` secret shows a line above the field that reopens the key dialog under its name, and the key dialog lists the chat's secrets with their state. `ReceiptRow.call_id` folds a call's rows into one line with one Undo; `ActivityStep.error` is shown under a failed step. Notes show `assistant_body` apart from `body` and send it only when edited. `secret_in_message` is drawn as a generic notice. Not yet: the summarise, draft-reply and add-to-calendar intents; a remove-secret action; the `not_password` action of the `secret_in_message` notice; the admin alert kind `encryption_key_missing` gets no special handling. Not yet either: the person's own Anthropic key (`PUT`/`DELETE /me/assistant-key`, `AssistantState.own_key` with `configured`, `hint`, `used_eur`, `applies`; `422 key_refused` with `provider_said`, `409 own_key_not_used`, `503 no_encryption_key`) as a row in the assistant settings, which while `applies` is false offers no Add, keeps Remove and says the server's provider does not use one; euros beside the allowance (`AssistantAllowance.used_eur`, null meaning unknown) and the `own_key_unreadable` unavailable reason. |
| Mail list | `components/mail/mail-list.tsx`, `hooks/use-selection.ts`, `lib/selection.ts` | partial | `v10.1.0` | Select All over a folder is a server-resolved scope; in a list grouped by conversation, unticking a row sends `exclude_thread_ids`. The web also sends the unticked rows' ids in `exclude_ids`, which keeps a conversation out after it merged into an older one; the app does not yet. A Move, Trash, Spam or Expunge after unticking a conversation that gained mail after the snapshot can answer `409` (the confirm count subtracts `thread_count`); the server's text is shown. |
| Orders & tickets | `src/mail_verdict/api/orders.py`; web `app/orders/`, `components/orders/` | partial | `v10.1.0` | Detach reads the order again and ignores the answer body, so `OrderDetachResponse` needs nothing. |
