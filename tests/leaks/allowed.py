"""
The readable columns that can hold any text at all.

A column the server stores as it is should not be able to hold content: a
CHECK constraint with the values or a pattern for codes makes sure of it, and
the gate sees that by itself. These have none, so for each somebody has looked
at what is written there. A new entry says: I looked, and neither a person nor
their mail can put a text of their own here.
"""

from __future__ import annotations

FREE_TEXT = frozenset({
    # Names and codes the server or PostIMAP writes, from lists in their code.
    "account_prefs.folder_order",
    "alembic_version.version_num",
    "alerts.dedupe_key",
    "alerts.kind",
    "assistant_items.kind",
    "assistant_items.state",
    "assistant_model_messages.role",
    "assistant_runs.claimed_by",
    "calendar_intake.method",
    "calendar_intake.status",
    "calendar_replies.partstat",
    "circuit_breakers.name",
    "circuit_breakers.state",
    "dav_notifications.action",
    "dav_sync_queue.payload",
    "glacier_messages.state",
    "invitation_set_aside.item",
    "journal.changed",
    "journal.row_id",
    "journal_cursors.consumer",
    "llm_usage.purpose",
    "message_embeddings.claimed_by",
    "message_embeddings.content_level",
    "message_embeddings.status",
    "order_jobs.claimed_by",
    "orders.icon",
    "outbox_submissions.kind",
    "pipeline_runs.claimed_by",
    "pipeline_runs.dedup_key",
    "pipeline_runs.origin",
    "pipeline_runs.status",
    "postimap_info.service_version",
    "push_subscriptions.muted_channels",
    "queue_state.name",
    "queue_state.state",
    "retention_entries.role",
    "settings.category",
    "sync_audit.action",
    "sync_notifications.action",
    "sync_queue.payload",
    "unlock_history.opener_kind",
    "usage_export_state.name",
    "user_identities.scopes",
    "user_settings.category",
    "webhook_deliveries.claimed_by",
    # Random names, checksums and the public halves of keys.
    "device_approvals.copy",
    "device_sessions.tag",
    "device_sessions.token_hash",
    "glacier_messages.content_sha256",
    "key_holders.key_id",
    "openers.public",
    "openers.tag",
    "person_keys.key_id",
    "person_keys.wrap_id",
    "push_subscriptions.endpoint_hash",
    "sign_in_probes.wrap_id",
    # Configured by whoever runs the server, or written about people by them.
    "llm_usage.model",
    "llm_usage.provider",
    "message_embeddings.model",
    "order_jobs.model",
    "orders.model",
    "provider_agreements.address",
    "provider_credentials.provider",
    "settings.data",
    "usage_export_state.last_error",
    "users.display_name",
    "users.email",
    "verdicts.model_used",
    # Ids the sign-in service gives.
    "access_key_events.subject",
    "device_sessions.access_subject",
    "sign_ins.handle",
    "sign_ins.subject",
    "user_identities.subject",
    # Chosen by somebody outside and meant to have a fixed form: the kind of a file, a mail or
    # calendar server's own marker, a date, a colour, a push relay's address, a
    # number a client gives its request. A constraint for the form would take
    # these off the list, and is what they should have.
    "alerts.recurrence_id",
    "assistant_attachments.content_type",
    "assistant_chats.starter_kind",
    "assistant_items.client_id",
    "attachments.content_type",
    "calendar_intake.recurrence_id",
    "calendar_prefs.color_override",
    "calendar_replies.recurrence_id",
    "dav_collections.color",
    "dav_collections.ctag",
    "dav_collections.supported_components",
    "dav_collections.sync_token",
    "dav_objects.etag",
    "folders.mailbox_id",
    "folders.separator",
    "glacier_attachments.content_type",
    "order_documents.content_type",
    "order_files.content_type",
    "push_subscriptions.relay_url",
})
