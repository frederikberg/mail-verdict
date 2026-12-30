-- PostIMAP's schema, contract version 2, as its migration installs it, without the
-- migration's own bookkeeping tables. Written by scripts/update_postimap_contract.py;
-- tests/setup/postimap_schema.py installs it.
SET check_function_bodies = false;

CREATE DOMAIN public.blind_hash AS bytea
	CONSTRAINT blind_hash_check CHECK (((VALUE IS NULL) OR (octet_length(VALUE) = 16)));

CREATE DOMAIN public.digest AS bytea
	CONSTRAINT digest_check CHECK (((VALUE IS NULL) OR (octet_length(VALUE) = 32)));

CREATE DOMAIN public.error_class AS text
	CONSTRAINT error_class_check CHECK ((VALUE = ANY (ARRAY['sign_in_refused'::text, 'host_unreachable'::text, 'tls_failed'::text, 'timeout'::text, 'server_refused'::text, 'not_found'::text, 'conflict'::text, 'too_large'::text, 'unconfirmed'::text, 'internal'::text])));

CREATE DOMAIN public.sealed AS bytea
	CONSTRAINT sealed_check CHECK (((VALUE IS NULL) OR ((octet_length(VALUE) >= 40) AND (SUBSTRING(VALUE FROM 1 FOR 2) = '\xa55e'::bytea))));

CREATE FUNCTION public.account_key_guard() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    AS $$
    BEGIN
      IF EXISTS (SELECT 1 FROM accounts WHERE id = OLD.account_id)
         OR EXISTS (SELECT 1 FROM dav_accounts WHERE id = OLD.dav_account_id) THEN
        IF OLD.retired_at IS NULL OR OLD.resealed_at IS NULL THEN
          RAISE EXCEPTION 'key % is still in use', OLD.wrap_id USING ERRCODE = 'check_violation';
        END IF;
        IF seal_key_in_use(COALESCE(OLD.account_id, OLD.dav_account_id), OLD.key_id) THEN
          RAISE EXCEPTION 'values under key % remain', OLD.wrap_id USING ERRCODE = 'check_violation';
        END IF;
      END IF;
      RETURN OLD;
    END
    $$;

CREATE TABLE public.journal (
    seq bigint NOT NULL,
    xid bigint DEFAULT ((pg_current_xact_id())::text)::bigint NOT NULL,
    tag integer DEFAULT (floor((random() * (2147483647)::double precision)))::integer NOT NULL,
    at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    account_id uuid NOT NULL,
    type text NOT NULL,
    op text NOT NULL,
    row_id text NOT NULL,
    container_id uuid,
    old_container_id uuid,
    msg_key public.blind_hash,
    changed text[],
    origin text NOT NULL,
    replay boolean DEFAULT false NOT NULL,
    CONSTRAINT journal_op_check CHECK ((op = ANY (ARRAY['insert'::text, 'update'::text, 'delete'::text, 'sync_complete'::text]))),
    CONSTRAINT journal_origin_check CHECK ((origin = ANY (ARRAY['sync'::text, 'app'::text]))),
    CONSTRAINT journal_type_check CHECK ((type = ANY (ARRAY['account'::text, 'folder'::text, 'message'::text, 'outbox'::text, 'notification'::text, 'dav_account'::text, 'dav_collection'::text, 'dav_object'::text, 'dav_notification'::text])))
);

CREATE FUNCTION public.journal_after(of_account uuid, after_xid bigint, after_seq bigint, max_lines integer) RETURNS SETOF public.journal
    LANGUAGE sql STABLE
    AS $$
      SELECT * FROM journal
      WHERE account_id = of_account
        AND (xid, seq) > (after_xid, after_seq)
        AND xid < pg_snapshot_xmin(pg_current_snapshot())::text::bigint
      ORDER BY xid, seq
      LIMIT max_lines
    $$;

CREATE FUNCTION public.journal_cursor_state(of_account uuid, at_xid bigint, at_seq bigint, at_tag integer) RETURNS text
    LANGUAGE sql STABLE
    AS $$
      SELECT CASE
        WHEN at_xid >= pg_snapshot_xmin(pg_current_snapshot())::text::bigint THEN 'stale'
        WHEN (f.xid, f.seq) > (at_xid, at_seq) THEN 'gap'
        WHEN at_tag IS NULL OR (f.xid, f.seq) = (at_xid, at_seq) THEN 'current'
        WHEN EXISTS (SELECT 1 FROM journal j WHERE j.seq = at_seq AND j.xid = at_xid AND j.tag = at_tag
                       AND j.account_id = of_account) THEN 'current'
        ELSE 'stale'
      END
      FROM (SELECT of_account AS account_id) a LEFT JOIN journal_floors f USING (account_id)
    $$;

CREATE FUNCTION public.journal_emit(of_account uuid, of_type text, of_op text, of_row text, container uuid DEFAULT NULL::uuid, old_container uuid DEFAULT NULL::uuid, changed_columns text[] DEFAULT NULL::text[], key public.blind_hash DEFAULT NULL::bytea, extra jsonb DEFAULT '{}'::jsonb) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    AS $$
    DECLARE line journal;
    BEGIN
      INSERT INTO journal (account_id, type, op, row_id, container_id, old_container_id, msg_key,
                           changed, origin, replay)
      VALUES (of_account, of_type, of_op, of_row, container, old_container, key, changed_columns,
              CASE WHEN COALESCE(current_setting('postimap.writer', true), '') = 'sync' THEN 'sync' ELSE 'app' END,
              COALESCE(current_setting('postimap.replay', true), '') = 'on')
      RETURNING * INTO line;
      PERFORM pg_notify('postimap_events', (jsonb_strip_nulls(jsonb_build_object(
        'v', 2, 'seq', line.seq, 'xid', line.xid, 'type', line.type, 'op', line.op,
        'id', line.row_id, 'account_id', line.account_id, 'container_id', line.container_id,
        'old_container_id', line.old_container_id, 'changed', to_jsonb(line.changed),
        'origin', line.origin, 'replay', NULLIF(line.replay, false)
      )) || extra)::text);
    END
    $$;

CREATE FUNCTION public.journal_now(OUT xid bigint, OUT seq bigint) RETURNS record
    LANGUAGE sql STABLE
    AS $$
      SELECT pg_snapshot_xmin(pg_current_snapshot())::text::bigint - 1, 9223372036854775807
    $$;

CREATE FUNCTION public.journal_purge(older_than timestamp with time zone) RETURNS bigint
    LANGUAGE plpgsql
    AS $$
    DECLARE removed bigint;
    BEGIN
      WITH gone AS (
        DELETE FROM journal WHERE at < older_than RETURNING account_id, xid, seq
      ), last AS (
        SELECT DISTINCT ON (account_id) account_id, xid, seq FROM gone ORDER BY account_id, xid DESC, seq DESC
      ), kept AS (
        INSERT INTO journal_floors (account_id, xid, seq) SELECT account_id, xid, seq FROM last
        ON CONFLICT (account_id) DO UPDATE SET xid = EXCLUDED.xid, seq = EXCLUDED.seq
          WHERE (EXCLUDED.xid, EXCLUDED.seq) > (journal_floors.xid, journal_floors.seq)
      )
      SELECT count(*) INTO removed FROM gone;
      RETURN removed;
    END
    $$;

CREATE FUNCTION public.key_holder_guard() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
    BEGIN
      IF NEW.generation < OLD.generation THEN
        RAISE EXCEPTION 'the generation of key holder % only grows', OLD.id USING ERRCODE = 'check_violation';
      END IF;
      NEW.updated_at := now();
      RETURN NEW;
    END
    $$;

CREATE FUNCTION public.notify_account_event() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    AS $$
    DECLARE
      kind text := TG_ARGV[0];
      changed text[] := '{}';
    BEGIN
      IF TG_OP = 'DELETE' THEN
        DELETE FROM journal WHERE account_id = OLD.id;
        DELETE FROM journal_floors WHERE account_id = OLD.id;
        PERFORM journal_emit(OLD.id, kind, 'delete', OLD.id::text);
        RETURN OLD;
      END IF;
      IF TG_OP = 'INSERT' THEN
        PERFORM journal_emit(NEW.id, kind, 'insert', NEW.id::text);
        RETURN NEW;
      END IF;
      IF COALESCE(current_setting('postimap.rekey', true), '') = 'on' THEN
        RETURN NEW;
      END IF;

      IF OLD.is_active IS DISTINCT FROM NEW.is_active THEN changed := array_append(changed, 'is_active'); END IF;
      IF OLD.state IS DISTINCT FROM NEW.state THEN changed := array_append(changed, 'state'); END IF;
      IF OLD.name IS DISTINCT FROM NEW.name THEN changed := array_append(changed, 'name'); END IF;
      IF NOT (COALESCE(current_setting('postimap.writer', true), '') = 'sync') AND OLD.connection IS DISTINCT FROM NEW.connection THEN
        changed := array_append(changed, 'connection');
      END IF;
      IF cardinality(changed) > 0 THEN
        PERFORM journal_emit(NEW.id, kind, 'update', NEW.id::text, changed_columns => changed);
      END IF;
      RETURN NEW;
    END
    $$;

CREATE FUNCTION public.notify_dav_collection_event() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    AS $$
    DECLARE changed text[] := '{}';
    BEGIN
      IF TG_OP = 'DELETE' THEN
        IF EXISTS (SELECT 1 FROM dav_accounts WHERE id = OLD.account_id) THEN
          PERFORM journal_emit(OLD.account_id, 'dav_collection', 'delete', OLD.id::text, OLD.id);
        END IF;
        RETURN OLD;
      END IF;
      IF TG_OP = 'INSERT' THEN
        PERFORM journal_emit(NEW.account_id, 'dav_collection', 'insert', NEW.id::text, NEW.id);
        RETURN NEW;
      END IF;
      IF COALESCE(current_setting('postimap.rekey', true), '') = 'on' THEN
        RETURN NEW;
      END IF;

      IF OLD.initial_sync_done IS DISTINCT FROM NEW.initial_sync_done AND NEW.initial_sync_done THEN
        PERFORM journal_emit(NEW.account_id, 'dav_collection', 'sync_complete', NEW.id::text, NEW.id,
                             extra => jsonb_build_object('backfill', true));
        RETURN NEW;
      END IF;

      IF OLD.display_name IS DISTINCT FROM NEW.display_name THEN changed := array_append(changed, 'display_name'); END IF;
      IF OLD.color IS DISTINCT FROM NEW.color THEN changed := array_append(changed, 'color'); END IF;
      IF OLD.deleted_at IS DISTINCT FROM NEW.deleted_at THEN changed := array_append(changed, 'deleted_at'); END IF;
      IF OLD.sync_error_class IS DISTINCT FROM NEW.sync_error_class THEN changed := array_append(changed, 'sync_error'); END IF;
      IF OLD.read_only IS DISTINCT FROM NEW.read_only THEN changed := array_append(changed, 'read_only'); END IF;
      IF OLD.backfill_total IS DISTINCT FROM NEW.backfill_total THEN changed := array_append(changed, 'backfill_total'); END IF;
      IF cardinality(changed) > 0 THEN
        PERFORM journal_emit(NEW.account_id, 'dav_collection', 'update', NEW.id::text, NEW.id,
                             changed_columns => changed);
      END IF;
      RETURN NEW;
    END
    $$;

CREATE FUNCTION public.notify_dav_notification_event() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    AS $$
    BEGIN
      PERFORM journal_emit(NEW.account_id, 'dav_notification', 'insert', NEW.id::text, NEW.collection_id,
                           extra => jsonb_strip_nulls(jsonb_build_object(
                             'action', NEW.action, 'object_id', NEW.object_id,
                             'error_class', NEW.error_class)));
      RETURN NEW;
    END
    $$;

CREATE FUNCTION public.notify_dav_object_event() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    AS $$
    DECLARE changed text[] := '{}';
    BEGIN
      IF TG_OP = 'DELETE' THEN
        IF EXISTS (SELECT 1 FROM dav_accounts WHERE id = OLD.account_id) THEN
          PERFORM journal_emit(OLD.account_id, 'dav_object', 'delete', OLD.id::text, OLD.collection_id);
        END IF;
        RETURN OLD;
      END IF;
      IF COALESCE(current_setting('postimap.backfill', true), '') = 'on' OR COALESCE(current_setting('postimap.rekey', true), '') = 'on' THEN
        RETURN NEW;
      END IF;
      IF TG_OP = 'INSERT' THEN
        PERFORM journal_emit(NEW.account_id, 'dav_object', 'insert', NEW.id::text, NEW.collection_id);
        RETURN NEW;
      END IF;

      IF OLD.data_digest IS DISTINCT FROM NEW.data_digest THEN changed := array_append(changed, 'data'); END IF;
      IF OLD.collection_id IS DISTINCT FROM NEW.collection_id THEN changed := array_append(changed, 'collection_id'); END IF;
      IF OLD.deleted_at IS DISTINCT FROM NEW.deleted_at THEN changed := array_append(changed, 'deleted_at'); END IF;
      IF OLD.etag IS DISTINCT FROM NEW.etag THEN changed := array_append(changed, 'etag'); END IF;
      IF OLD.envelope IS DISTINCT FROM NEW.envelope THEN changed := array_append(changed, 'envelope'); END IF;
      IF OLD.dtstart IS DISTINCT FROM NEW.dtstart THEN changed := array_append(changed, 'dtstart'); END IF;
      IF OLD.dtend IS DISTINCT FROM NEW.dtend THEN changed := array_append(changed, 'dtend'); END IF;
      IF OLD.status IS DISTINCT FROM NEW.status THEN changed := array_append(changed, 'status'); END IF;
      IF cardinality(changed) > 0 THEN
        PERFORM journal_emit(
          NEW.account_id, 'dav_object', 'update', NEW.id::text, NEW.collection_id,
          CASE WHEN OLD.collection_id IS DISTINCT FROM NEW.collection_id THEN OLD.collection_id END,
          changed);
      END IF;
      RETURN NEW;
    END
    $$;

CREATE FUNCTION public.notify_dav_sync_queue_insert() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
    BEGIN
      PERFORM pg_notify('dav_sync_queue_' || NEW.account_id::text,
                        json_build_object('id', NEW.id, 'action', NEW.action)::text);
      RETURN NEW;
    END
    $$;

CREATE FUNCTION public.notify_folder_event() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    AS $$
    DECLARE changed text[] := '{}';
    BEGIN
      IF TG_OP = 'DELETE' THEN
        IF EXISTS (SELECT 1 FROM accounts WHERE id = OLD.account_id) THEN
          PERFORM journal_emit(OLD.account_id, 'folder', 'delete', OLD.id::text, OLD.id);
        END IF;
        RETURN OLD;
      END IF;
      IF TG_OP = 'INSERT' THEN
        PERFORM journal_emit(NEW.account_id, 'folder', 'insert', NEW.id::text, NEW.id);
        RETURN NEW;
      END IF;
      IF COALESCE(current_setting('postimap.rekey', true), '') = 'on' THEN
        RETURN NEW;
      END IF;

      IF OLD.initial_sync_done IS DISTINCT FROM NEW.initial_sync_done AND NEW.initial_sync_done THEN
        PERFORM journal_emit(NEW.account_id, 'folder', 'sync_complete', NEW.id::text, NEW.id,
                             extra => jsonb_build_object('backfill', true));
        RETURN NEW;
      END IF;

      IF OLD.imap_name_hash IS DISTINCT FROM NEW.imap_name_hash THEN changed := array_append(changed, 'imap_name'); END IF;
      IF OLD.display_name IS DISTINCT FROM NEW.display_name THEN changed := array_append(changed, 'display_name'); END IF;
      IF OLD.special_use IS DISTINCT FROM NEW.special_use THEN changed := array_append(changed, 'special_use'); END IF;
      IF OLD.deleted_at IS DISTINCT FROM NEW.deleted_at THEN changed := array_append(changed, 'deleted_at'); END IF;
      IF OLD.backfill_total IS DISTINCT FROM NEW.backfill_total THEN changed := array_append(changed, 'backfill_total'); END IF;
      IF cardinality(changed) > 0 THEN
        PERFORM journal_emit(NEW.account_id, 'folder', 'update', NEW.id::text, NEW.id, changed_columns => changed);
      END IF;
      RETURN NEW;
    END
    $$;

CREATE FUNCTION public.notify_keys() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    AS $$
    DECLARE holder uuid;
    BEGIN
      IF TG_TABLE_NAME = 'key_holders' THEN
        holder := COALESCE(NEW.id, OLD.id);
      ELSE
        SELECT COALESCE(a.key_holder_id, d.key_holder_id) INTO holder
        FROM (SELECT COALESCE(NEW.account_id, OLD.account_id) AS account_id,
                     COALESCE(NEW.dav_account_id, OLD.dav_account_id) AS dav_account_id) k
        LEFT JOIN accounts a ON a.id = k.account_id
        LEFT JOIN dav_accounts d ON d.id = k.dav_account_id;
      END IF;
      IF holder IS NOT NULL THEN
        PERFORM pg_notify('postimap_keys', jsonb_build_object('v', 2, 'key_holder_id', holder)::text);
      END IF;
      RETURN NULL;
    END
    $$;

CREATE FUNCTION public.notify_message_event() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    AS $$
    DECLARE changed text[] := '{}';
    BEGIN
      IF TG_OP = 'DELETE' THEN
        IF EXISTS (SELECT 1 FROM accounts WHERE id = OLD.account_id) THEN
          PERFORM journal_emit(OLD.account_id, 'message', 'delete', OLD.id::text, OLD.folder_id, key => OLD.msg_key);
        END IF;
        RETURN OLD;
      END IF;
      IF COALESCE(current_setting('postimap.backfill', true), '') = 'on' OR COALESCE(current_setting('postimap.rekey', true), '') = 'on' THEN
        RETURN NEW;
      END IF;
      IF TG_OP = 'INSERT' THEN
        PERFORM journal_emit(NEW.account_id, 'message', 'insert', NEW.id::text, NEW.folder_id, key => NEW.msg_key);
        RETURN NEW;
      END IF;

      IF OLD.is_seen IS DISTINCT FROM NEW.is_seen THEN changed := array_append(changed, 'is_seen'); END IF;
      IF OLD.is_flagged IS DISTINCT FROM NEW.is_flagged THEN changed := array_append(changed, 'is_flagged'); END IF;
      IF OLD.is_answered IS DISTINCT FROM NEW.is_answered THEN changed := array_append(changed, 'is_answered'); END IF;
      IF OLD.is_draft IS DISTINCT FROM NEW.is_draft THEN changed := array_append(changed, 'is_draft'); END IF;
      IF OLD.is_deleted IS DISTINCT FROM NEW.is_deleted THEN changed := array_append(changed, 'is_deleted'); END IF;
      IF OLD.keywords_hashes IS DISTINCT FROM NEW.keywords_hashes THEN changed := array_append(changed, 'keywords'); END IF;
      IF OLD.folder_id IS DISTINCT FROM NEW.folder_id THEN changed := array_append(changed, 'folder_id'); END IF;
      IF OLD.imap_uid IS DISTINCT FROM NEW.imap_uid THEN changed := array_append(changed, 'imap_uid'); END IF;
      IF OLD.expunged_at IS DISTINCT FROM NEW.expunged_at THEN changed := array_append(changed, 'expunged_at'); END IF;
      IF OLD.envelope IS DISTINCT FROM NEW.envelope THEN changed := array_append(changed, 'envelope'); END IF;
      IF OLD.received_at IS DISTINCT FROM NEW.received_at THEN changed := array_append(changed, 'received_at'); END IF;
      IF cardinality(changed) > 0 THEN
        PERFORM journal_emit(
          NEW.account_id, 'message', 'update', NEW.id::text, NEW.folder_id,
          CASE WHEN OLD.folder_id IS DISTINCT FROM NEW.folder_id THEN OLD.folder_id END,
          changed, NEW.msg_key);
      END IF;
      RETURN NEW;
    END
    $$;

CREATE FUNCTION public.notify_notification_event() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    AS $$
    BEGIN
      PERFORM journal_emit(NEW.account_id, 'notification', 'insert', NEW.id::text, NEW.folder_id,
                           extra => jsonb_strip_nulls(jsonb_build_object(
                             'action', NEW.action, 'message_id', NEW.message_id,
                             'error_class', NEW.error_class)));
      RETURN NEW;
    END
    $$;

CREATE FUNCTION public.notify_outbox_event() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    AS $$
    BEGIN
      IF TG_OP = 'DELETE' THEN
        IF EXISTS (SELECT 1 FROM accounts WHERE id = OLD.account_id) THEN
          PERFORM journal_emit(OLD.account_id, 'outbox', 'delete', OLD.id::text);
        END IF;
        RETURN OLD;
      END IF;
      IF TG_OP = 'INSERT' THEN
        PERFORM journal_emit(NEW.account_id, 'outbox', 'insert', NEW.id::text);
      ELSIF OLD.status IS DISTINCT FROM NEW.status THEN
        PERFORM journal_emit(NEW.account_id, 'outbox', 'update', NEW.id::text, changed_columns => ARRAY['status']);
      END IF;
      RETURN NEW;
    END
    $$;

CREATE FUNCTION public.notify_outbox_insert() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
    BEGIN
      PERFORM pg_notify('outbox_' || NEW.account_id::text, json_build_object('id', NEW.id)::text);
      RETURN NEW;
    END
    $$;

CREATE FUNCTION public.notify_sign_in_probe() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
    BEGIN
      PERFORM pg_notify('postimap_probes', jsonb_build_object('v', 2, 'id', NEW.id, 'status', NEW.status)::text);
      RETURN NEW;
    END
    $$;

CREATE FUNCTION public.notify_sync_queue_insert() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
    BEGIN
      PERFORM pg_notify('sync_queue_' || NEW.account_id::text,
                        json_build_object('id', NEW.id, 'action', NEW.action)::text);
      RETURN NEW;
    END
    $$;

CREATE FUNCTION public.seal_key_in_use(of_account uuid, of_key bytea) RETURNS boolean
    LANGUAGE plpgsql STABLE SECURITY DEFINER
    AS $_$
    DECLARE
      item record;
      found_one boolean;
    BEGIN
      FOR item IN
        SELECT a.attrelid::regclass AS name,
               string_agg(format('substring(%I FROM 4 FOR 8) = $2', a.attname), ' OR ') AS named,
               EXISTS (SELECT 1 FROM pg_attribute o
                       WHERE o.attrelid = a.attrelid AND o.attname = 'account_id') AS by_account
        FROM pg_attribute a
        JOIN pg_class c ON c.oid = a.attrelid AND c.relkind = 'r'
        WHERE a.atttypid = 'sealed'::regtype AND NOT a.attisdropped
        GROUP BY a.attrelid
      LOOP
        EXECUTE format('SELECT EXISTS (SELECT 1 FROM %s WHERE (%s)%s)', item.name, item.named,
                       CASE WHEN item.by_account THEN ' AND account_id = $1' ELSE ' AND $1 IS NOT NULL' END)
          INTO found_one USING of_account, of_key;
        IF found_one THEN RETURN true; END IF;
      END LOOP;
      RETURN EXISTS (SELECT 1 FROM sync_queue WHERE account_id = of_account
                       AND position('a55e01' || encode(of_key, 'hex') IN payload::text) > 0)
          OR EXISTS (SELECT 1 FROM dav_sync_queue WHERE account_id = of_account
                       AND position('a55e01' || encode(of_key, 'hex') IN payload::text) > 0);
    END
    $_$;

CREATE FUNCTION public.set_updated_at() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
    BEGIN
      IF NOT (COALESCE(current_setting('postimap.rekey', true), '') = 'on') AND NEW IS DISTINCT FROM OLD THEN
        NEW.updated_at := now();
      END IF;
      RETURN NEW;
    END
    $$;

CREATE FUNCTION public.trg_dav_collection_counts() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    AS $$
    DECLARE
      old_vis int := 0;
      new_vis int := 0;
    BEGIN
      IF TG_OP IN ('UPDATE', 'DELETE') AND OLD.deleted_at IS NULL THEN
        old_vis := 1;
      END IF;
      IF TG_OP IN ('UPDATE', 'INSERT') AND NEW.deleted_at IS NULL THEN
        new_vis := 1;
      END IF;

      IF TG_OP = 'UPDATE' AND OLD.collection_id IS DISTINCT FROM NEW.collection_id THEN
        UPDATE dav_collections SET total_count = total_count - old_vis WHERE id = OLD.collection_id;
        UPDATE dav_collections SET total_count = total_count + new_vis WHERE id = NEW.collection_id;
      ELSIF (new_vis - old_vis) <> 0 THEN
        UPDATE dav_collections SET total_count = total_count + (new_vis - old_vis)
          WHERE id = COALESCE(NEW.collection_id, OLD.collection_id);
      END IF;
      RETURN NULL;
    END
    $$;

CREATE FUNCTION public.trg_dav_collection_create() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    AS $$
    BEGIN
      IF NOT (COALESCE(current_setting('postimap.writer', true), '') = 'sync') THEN
        INSERT INTO dav_sync_queue (account_id, collection_id, action, payload)
        VALUES (NEW.account_id, NEW.id, 'mkcol', jsonb_build_object(
          'kind', NEW.kind, 'slug', encode(NEW.slug, 'hex'), 'display_name', encode(NEW.display_name, 'hex')));
      END IF;
      RETURN NEW;
    END
    $$;

CREATE FUNCTION public.trg_dav_collection_delete() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    AS $$
    BEGIN
      IF NOT (COALESCE(current_setting('postimap.writer', true), '') = 'sync') AND OLD.deleted_at IS NULL AND NEW.deleted_at IS NOT NULL THEN
        INSERT INTO dav_sync_queue (account_id, collection_id, action, payload)
        VALUES (NEW.account_id, NEW.id, 'rmcol', jsonb_build_object('href', encode(NEW.href, 'hex')));
      END IF;
      RETURN NEW;
    END
    $$;

CREATE FUNCTION public.trg_dav_collection_props() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    AS $$
    BEGIN
      IF NOT (COALESCE(current_setting('postimap.writer', true), '') = 'sync') AND NOT (COALESCE(current_setting('postimap.rekey', true), '') = 'on') THEN
        INSERT INTO dav_sync_queue (account_id, collection_id, action, payload)
        VALUES (NEW.account_id, NEW.id, 'proppatch', jsonb_build_object(
          'display_name', encode(NEW.display_name, 'hex'), 'color', NEW.color,
          'description', encode(NEW.description, 'hex')));
      END IF;
      RETURN NEW;
    END
    $$;

CREATE FUNCTION public.trg_dav_object_delete() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    AS $$
    BEGIN
      IF NOT (COALESCE(current_setting('postimap.writer', true), '') = 'sync') AND OLD.deleted_at IS NULL AND NEW.deleted_at IS NOT NULL THEN
        INSERT INTO dav_sync_queue (account_id, collection_id, object_id, action, payload)
        VALUES (NEW.account_id, NEW.collection_id, NEW.id, 'delete',
                jsonb_build_object('href', encode(NEW.href, 'hex'), 'etag', NEW.etag));
      END IF;
      RETURN NEW;
    END
    $$;

CREATE FUNCTION public.trg_dav_object_move() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    AS $$
    BEGIN
      IF NOT (COALESCE(current_setting('postimap.writer', true), '') = 'sync') AND OLD.collection_id IS DISTINCT FROM NEW.collection_id THEN
        INSERT INTO dav_sync_queue (account_id, collection_id, object_id, action, payload)
        VALUES (NEW.account_id, NEW.collection_id, NEW.id, 'move', jsonb_build_object(
          'from_collection_id', OLD.collection_id, 'old_href', encode(OLD.href, 'hex'), 'old_etag', OLD.etag));
        NEW.etag := NULL;
      END IF;
      RETURN NEW;
    END
    $$;

CREATE FUNCTION public.trg_dav_object_put() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    AS $$
    BEGIN
      IF COALESCE(current_setting('postimap.writer', true), '') = 'sync' THEN
        RETURN NEW;
      END IF;
      IF TG_OP = 'INSERT' OR OLD.data_digest IS DISTINCT FROM NEW.data_digest THEN
        INSERT INTO dav_sync_queue (account_id, collection_id, object_id, action, payload)
        VALUES (NEW.account_id, NEW.collection_id, NEW.id, 'put',
                jsonb_build_object('href', encode(NEW.href, 'hex'), 'etag', NEW.etag));
      END IF;
      RETURN NEW;
    END
    $$;

CREATE FUNCTION public.trg_dav_object_same_data() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    AS $$
    BEGIN
      IF NOT (COALESCE(current_setting('postimap.rekey', true), '') = 'on') AND NEW.data_digest = OLD.data_digest THEN
        NEW.data := OLD.data;
        IF NOT (COALESCE(current_setting('postimap.writer', true), '') = 'sync') AND (
          SELECT status FROM dav_sync_queue WHERE object_id = NEW.id AND action = 'put'
          ORDER BY id DESC LIMIT 1
        ) = 'dead' THEN
          INSERT INTO dav_sync_queue (account_id, collection_id, object_id, action, payload)
          VALUES (NEW.account_id, NEW.collection_id, NEW.id, 'put',
                  jsonb_build_object('href', encode(NEW.href, 'hex'), 'etag', NEW.etag));
        END IF;
      END IF;
      RETURN NEW;
    END
    $$;

CREATE FUNCTION public.trg_dav_object_set_kind() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    AS $$
    BEGIN
      SELECT kind INTO NEW.kind FROM dav_collections WHERE id = NEW.collection_id;
      RETURN NEW;
    END
    $$;

CREATE FUNCTION public.trg_folder_counts() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    AS $$
    DECLARE
      old_vis int := 0; old_unread int := 0;
      new_vis int := 0; new_unread int := 0;
    BEGIN
      IF TG_OP IN ('UPDATE', 'DELETE') AND OLD.expunged_at IS NULL THEN
        old_vis := 1; old_unread := CASE WHEN NOT OLD.is_seen THEN 1 ELSE 0 END;
      END IF;
      IF TG_OP IN ('UPDATE', 'INSERT') AND NEW.expunged_at IS NULL THEN
        new_vis := 1; new_unread := CASE WHEN NOT NEW.is_seen THEN 1 ELSE 0 END;
      END IF;

      IF TG_OP = 'UPDATE' AND OLD.folder_id IS DISTINCT FROM NEW.folder_id THEN
        UPDATE folders SET total_count = total_count - old_vis, unread_count = unread_count - old_unread
          WHERE id = OLD.folder_id;
        UPDATE folders SET total_count = total_count + new_vis, unread_count = unread_count + new_unread
          WHERE id = NEW.folder_id;
      ELSIF (new_vis - old_vis) <> 0 OR (new_unread - old_unread) <> 0 THEN
        UPDATE folders SET total_count = total_count + (new_vis - old_vis),
                           unread_count = unread_count + (new_unread - old_unread)
          WHERE id = COALESCE(NEW.folder_id, OLD.folder_id);
      END IF;
      RETURN NULL;
    END
    $$;

CREATE FUNCTION public.trg_folder_create() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    AS $$
    BEGIN
      IF NOT (COALESCE(current_setting('postimap.writer', true), '') = 'sync') THEN
        INSERT INTO sync_queue (account_id, folder_id, action, payload)
        VALUES (NEW.account_id, NEW.id, 'folder_create',
                jsonb_build_object('imap_name', encode(NEW.imap_name, 'hex')));
      END IF;
      RETURN NEW;
    END
    $$;

CREATE FUNCTION public.trg_folder_delete() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    AS $$
    BEGIN
      IF NOT (COALESCE(current_setting('postimap.writer', true), '') = 'sync') AND OLD.deleted_at IS NULL AND NEW.deleted_at IS NOT NULL THEN
        INSERT INTO sync_queue (account_id, folder_id, action, payload)
        VALUES (NEW.account_id, NEW.id, 'folder_delete',
                jsonb_build_object('imap_name', encode(NEW.imap_name, 'hex')));
      END IF;
      RETURN NEW;
    END
    $$;

CREATE FUNCTION public.trg_message_expunge() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    AS $$
    BEGIN
      IF NOT (COALESCE(current_setting('postimap.writer', true), '') = 'sync') AND OLD.expunged_at IS NULL AND NEW.expunged_at IS NOT NULL THEN
        INSERT INTO sync_queue (account_id, message_id, action, payload)
        VALUES (NEW.account_id, NEW.id, 'delete',
                jsonb_build_object('imap_uid', NEW.imap_uid::text, 'folder_id', NEW.folder_id));
      END IF;
      RETURN NEW;
    END
    $$;

CREATE FUNCTION public.trg_message_flag_change() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    AS $$
    DECLARE
      flag_name text;
      was boolean;
      now_is boolean;
      hash bytea;
    BEGIN
      IF COALESCE(current_setting('postimap.writer', true), '') = 'sync' THEN
        RETURN NEW;
      END IF;

      FOR flag_name, was, now_is IN VALUES
        ('\Seen', OLD.is_seen, NEW.is_seen), ('\Flagged', OLD.is_flagged, NEW.is_flagged),
        ('\Answered', OLD.is_answered, NEW.is_answered), ('\Draft', OLD.is_draft, NEW.is_draft),
        ('\Deleted', OLD.is_deleted, NEW.is_deleted)
      LOOP
        IF was IS DISTINCT FROM now_is THEN
          INSERT INTO sync_queue (account_id, message_id, action, payload)
          VALUES (NEW.account_id, NEW.id, CASE WHEN now_is THEN 'flag_add' ELSE 'flag_remove' END,
                  jsonb_build_object('flag', flag_name));
        END IF;
      END LOOP;

      -- A keyword is named by its hash; the sealed list it is read from travels along,
      -- since the row may hold another list by the time the entry is processed.
      IF OLD.keywords_hashes IS DISTINCT FROM NEW.keywords_hashes THEN
        FOREACH hash IN ARRAY NEW.keywords_hashes LOOP
          IF hash <> ALL (OLD.keywords_hashes) THEN
            INSERT INTO sync_queue (account_id, message_id, action, payload)
            VALUES (NEW.account_id, NEW.id, 'flag_add', jsonb_build_object(
              'keyword_hash', encode(hash, 'hex'), 'keywords', encode(NEW.keywords, 'hex')));
          END IF;
        END LOOP;
        FOREACH hash IN ARRAY OLD.keywords_hashes LOOP
          IF hash <> ALL (NEW.keywords_hashes) THEN
            INSERT INTO sync_queue (account_id, message_id, action, payload)
            VALUES (NEW.account_id, NEW.id, 'flag_remove', jsonb_build_object(
              'keyword_hash', encode(hash, 'hex'), 'keywords', encode(OLD.keywords, 'hex')));
          END IF;
        END LOOP;
      END IF;
      RETURN NEW;
    END
    $$;

CREATE FUNCTION public.trg_message_move() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    AS $$
    BEGIN
      IF NOT (COALESCE(current_setting('postimap.writer', true), '') = 'sync') AND OLD.folder_id IS DISTINCT FROM NEW.folder_id THEN
        INSERT INTO sync_queue (account_id, message_id, action, payload)
        VALUES (NEW.account_id, NEW.id, 'move', jsonb_build_object(
          'from_folder_id', OLD.folder_id, 'to_folder_id', NEW.folder_id,
          'old_imap_uid', OLD.imap_uid::text));
      END IF;
      RETURN NEW;
    END
    $$;

CREATE TABLE public.account_keys (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    account_id uuid,
    dav_account_id uuid,
    purpose text NOT NULL,
    key_id bytea,
    wrap_id text NOT NULL,
    wrapped bytea NOT NULL,
    retired_at timestamp with time zone,
    resealed_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT account_keys_check CHECK (((account_id IS NULL) <> (dav_account_id IS NULL))),
    CONSTRAINT account_keys_check1 CHECK (((purpose = 'seal'::text) = (key_id IS NOT NULL))),
    CONSTRAINT account_keys_check2 CHECK (((purpose = 'seal'::text) OR (retired_at IS NULL))),
    CONSTRAINT account_keys_check3 CHECK (((resealed_at IS NULL) OR (retired_at IS NOT NULL))),
    CONSTRAINT account_keys_key_id_check CHECK ((octet_length(key_id) = 8)),
    CONSTRAINT account_keys_purpose_check CHECK ((purpose = ANY (ARRAY['seal'::text, 'lookup'::text])))
);

CREATE TABLE public.accounts (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    key_holder_id uuid NOT NULL,
    name public.sealed NOT NULL,
    connection public.sealed NOT NULL,
    is_active boolean DEFAULT true NOT NULL,
    state text DEFAULT 'created'::text NOT NULL,
    state_error public.sealed,
    state_error_class public.error_class,
    capabilities public.sealed,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT accounts_check CHECK (((state_error IS NULL) = (state_error_class IS NULL))),
    CONSTRAINT accounts_state_check CHECK ((state = ANY (ARRAY['created'::text, 'syncing'::text, 'active'::text, 'error'::text, 'locked'::text, 'disabled'::text])))
);

CREATE TABLE public.attachments (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    message_id uuid NOT NULL,
    filename public.sealed,
    content_type text,
    content_id public.sealed,
    is_inline boolean DEFAULT false NOT NULL,
    size_bytes integer,
    data public.sealed,
    data_digest public.digest,
    CONSTRAINT attachments_check CHECK (((data IS NULL) = (data_digest IS NULL))),
    CONSTRAINT attachments_content_type_check CHECK ((content_type ~ '^[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*$'::text))
);

CREATE TABLE public.dav_accounts (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    key_holder_id uuid NOT NULL,
    name public.sealed NOT NULL,
    connection public.sealed NOT NULL,
    is_active boolean DEFAULT true NOT NULL,
    state text DEFAULT 'created'::text NOT NULL,
    state_error public.sealed,
    state_error_class public.error_class,
    error_count integer DEFAULT 0 NOT NULL,
    discovered public.sealed,
    has_calendars boolean DEFAULT false NOT NULL,
    has_addressbooks boolean DEFAULT false NOT NULL,
    last_polled_at timestamp with time zone,
    waiting_since timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT dav_accounts_check CHECK (((state_error IS NULL) = (state_error_class IS NULL))),
    CONSTRAINT dav_accounts_state_check CHECK ((state = ANY (ARRAY['created'::text, 'syncing'::text, 'active'::text, 'error'::text, 'locked'::text, 'disabled'::text])))
);

CREATE TABLE public.dav_collections (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    account_id uuid NOT NULL,
    kind text NOT NULL,
    href public.sealed,
    href_hash public.blind_hash,
    slug public.sealed NOT NULL,
    display_name public.sealed,
    color text,
    description public.sealed,
    supported_components text[],
    read_only boolean DEFAULT false NOT NULL,
    sync_tier text,
    sync_token text,
    ctag text,
    initial_sync_done boolean DEFAULT false NOT NULL,
    backfill_total integer,
    total_count integer DEFAULT 0 NOT NULL,
    last_synced_at timestamp with time zone,
    last_full_reconcile_at timestamp with time zone,
    sync_error public.sealed,
    sync_error_class public.error_class,
    deleted_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT dav_collections_check CHECK (((href IS NULL) = (href_hash IS NULL))),
    CONSTRAINT dav_collections_check1 CHECK (((sync_error IS NULL) = (sync_error_class IS NULL))),
    CONSTRAINT dav_collections_color_check CHECK ((color ~ '^#[0-9A-Fa-f]{3,8}$'::text)),
    CONSTRAINT dav_collections_kind_check CHECK ((kind = ANY (ARRAY['calendar'::text, 'addressbook'::text]))),
    CONSTRAINT dav_collections_supported_components_check CHECK ((supported_components <@ '{VEVENT,VTODO,VJOURNAL,VFREEBUSY,VAVAILABILITY,VPOLL,VALARM,VTIMEZONE}'::text[])),
    CONSTRAINT dav_collections_sync_tier_check CHECK ((sync_tier = ANY (ARRAY['sync'::text, 'ctag'::text, 'full'::text])))
);

CREATE TABLE public.dav_notifications (
    id bigint NOT NULL,
    account_id uuid NOT NULL,
    action text NOT NULL,
    collection_id uuid,
    object_id uuid,
    error public.sealed,
    error_class public.error_class,
    detail public.sealed,
    acknowledged_at timestamp with time zone,
    reverted_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT dav_notifications_check CHECK (((error IS NULL) = (error_class IS NULL)))
);

ALTER TABLE public.dav_notifications ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.dav_notifications_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.dav_objects (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    account_id uuid NOT NULL,
    collection_id uuid NOT NULL,
    kind text NOT NULL,
    href public.sealed,
    href_hash public.blind_hash,
    etag text,
    data public.sealed NOT NULL,
    data_digest public.digest NOT NULL,
    uid_hash public.blind_hash,
    envelope public.sealed,
    component text,
    dtstart timestamp with time zone,
    dtend timestamp with time zone,
    all_day boolean DEFAULT false NOT NULL,
    is_recurring boolean DEFAULT false NOT NULL,
    has_exceptions boolean DEFAULT false NOT NULL,
    is_group boolean DEFAULT false NOT NULL,
    status text,
    sequence integer,
    last_modified timestamp with time zone,
    size_bytes integer,
    deleted_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT dav_objects_check CHECK (((href IS NULL) = (href_hash IS NULL))),
    CONSTRAINT dav_objects_component_check CHECK ((component = ANY (ARRAY['VEVENT'::text, 'VTODO'::text, 'VJOURNAL'::text, 'VCARD'::text]))),
    CONSTRAINT dav_objects_kind_check CHECK ((kind = ANY (ARRAY['calendar'::text, 'addressbook'::text]))),
    CONSTRAINT dav_objects_status_check CHECK (((status IS NULL) OR (status ~ '^[A-Z-]{1,20}$'::text)))
);

CREATE TABLE public.dav_sync_queue (
    id bigint NOT NULL,
    account_id uuid NOT NULL,
    collection_id uuid,
    object_id uuid,
    action text NOT NULL,
    payload jsonb DEFAULT '{}'::jsonb NOT NULL,
    status text DEFAULT 'pending'::text NOT NULL,
    attempts integer DEFAULT 0 NOT NULL,
    max_attempts integer DEFAULT 5 NOT NULL,
    error public.sealed,
    error_class public.error_class,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    processed_at timestamp with time zone,
    next_retry_at timestamp with time zone DEFAULT now(),
    CONSTRAINT dav_sync_queue_action_check CHECK ((action = ANY (ARRAY['put'::text, 'move'::text, 'delete'::text, 'mkcol'::text, 'proppatch'::text, 'rmcol'::text]))),
    CONSTRAINT dav_sync_queue_check CHECK (((error IS NULL) = (error_class IS NULL))),
    CONSTRAINT dav_sync_queue_status_check CHECK ((status = ANY (ARRAY['pending'::text, 'processing'::text, 'completed'::text, 'failed'::text, 'dead'::text])))
);

ALTER TABLE public.dav_sync_queue ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.dav_sync_queue_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.folder_replays (
    folder_id uuid NOT NULL,
    msg_key public.blind_hash NOT NULL
);

CREATE TABLE public.folders (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    account_id uuid NOT NULL,
    imap_name public.sealed NOT NULL,
    imap_name_hash public.blind_hash NOT NULL,
    display_name public.sealed,
    separator character(1),
    mailbox_id text,
    special_use text,
    uidvalidity bigint,
    uidnext bigint,
    highestmodseq bigint,
    total_count integer DEFAULT 0 NOT NULL,
    unread_count integer DEFAULT 0 NOT NULL,
    subscribed boolean DEFAULT true NOT NULL,
    idle_requested boolean DEFAULT false NOT NULL,
    idle_status text,
    initial_sync_done boolean DEFAULT false NOT NULL,
    backfill_total integer,
    last_synced_at timestamp with time zone,
    sync_error public.sealed,
    sync_error_class public.error_class,
    deleted_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT folders_check CHECK (((sync_error IS NULL) = (sync_error_class IS NULL))),
    CONSTRAINT folders_idle_status_check CHECK ((idle_status = ANY (ARRAY['off'::text, 'watching'::text, 'unsupported'::text, 'failed'::text]))),
    CONSTRAINT folders_special_use_check CHECK ((special_use = ANY (ARRAY['inbox'::text, 'sent'::text, 'drafts'::text, 'trash'::text, 'junk'::text, 'archive'::text, 'all'::text, 'flagged'::text])))
);

CREATE TABLE public.journal_floors (
    account_id uuid NOT NULL,
    xid bigint NOT NULL,
    seq bigint NOT NULL
);

ALTER TABLE public.journal ALTER COLUMN seq ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.journal_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.key_holders (
    id uuid NOT NULL,
    generation bigint NOT NULL,
    key_id text NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT key_holders_generation_check CHECK ((generation > 0))
);

CREATE TABLE public.messages (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    account_id uuid NOT NULL,
    folder_id uuid NOT NULL,
    imap_uid bigint,
    thread_id uuid DEFAULT gen_random_uuid() NOT NULL,
    msg_key public.blind_hash NOT NULL,
    message_id public.sealed,
    message_id_hash public.blind_hash,
    in_reply_to public.sealed,
    "references" public.sealed,
    envelope public.sealed NOT NULL,
    body_text public.sealed,
    body_html public.sealed,
    raw_headers public.sealed,
    raw_source public.sealed,
    raw_source_digest public.digest,
    received_at timestamp with time zone,
    arrived_at timestamp with time zone DEFAULT now() NOT NULL,
    size_bytes integer,
    modseq bigint,
    is_truncated boolean DEFAULT false NOT NULL,
    is_seen boolean DEFAULT false NOT NULL,
    is_flagged boolean DEFAULT false NOT NULL,
    is_answered boolean DEFAULT false NOT NULL,
    is_draft boolean DEFAULT false NOT NULL,
    is_deleted boolean DEFAULT false NOT NULL,
    keywords public.sealed,
    keywords_hashes bytea[] DEFAULT '{}'::bytea[] NOT NULL,
    expunged_at timestamp with time zone,
    removed_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT messages_check CHECK (((message_id IS NULL) = (message_id_hash IS NULL))),
    CONSTRAINT messages_check1 CHECK (((raw_source IS NULL) = (raw_source_digest IS NULL))),
    CONSTRAINT messages_check2 CHECK (((keywords IS NULL) = (cardinality(keywords_hashes) = 0)))
);

CREATE TABLE public.outbox (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    account_id uuid NOT NULL,
    kind text NOT NULL,
    draft public.sealed,
    raw_source public.sealed,
    target_folder_id uuid,
    internal_date timestamp with time zone,
    replaces_message_id uuid,
    status text DEFAULT 'pending'::text NOT NULL,
    error public.sealed,
    error_class public.error_class,
    attempts integer DEFAULT 0 NOT NULL,
    max_attempts integer DEFAULT 5 NOT NULL,
    next_retry_at timestamp with time zone DEFAULT now() NOT NULL,
    sent_message_id public.sealed,
    sent_msg_key public.blind_hash,
    sent_at timestamp with time zone,
    cleared_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT outbox_check CHECK (((error IS NULL) = (error_class IS NULL))),
    CONSTRAINT outbox_check1 CHECK (((sent_message_id IS NULL) = (sent_msg_key IS NULL))),
    CONSTRAINT outbox_content_for_kind CHECK (
CASE
    WHEN (cleared_at IS NOT NULL) THEN ((draft IS NULL) AND (raw_source IS NULL) AND (status = ANY (ARRAY['sent'::text, 'dead'::text])))
    WHEN (kind = 'append'::text) THEN (raw_source IS NOT NULL)
    ELSE (draft IS NOT NULL)
END),
    CONSTRAINT outbox_kind_check CHECK ((kind = ANY (ARRAY['send'::text, 'draft'::text, 'append'::text]))),
    CONSTRAINT outbox_status_check CHECK ((status = ANY (ARRAY['pending'::text, 'processing'::text, 'sent'::text, 'failed'::text, 'dead'::text])))
);

CREATE TABLE public.outbox_attachments (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    outbox_id uuid NOT NULL,
    meta public.sealed NOT NULL,
    data public.sealed NOT NULL
);

CREATE TABLE public.postimap_info (
    singleton boolean DEFAULT true NOT NULL,
    contract_version integer NOT NULL,
    service_version text DEFAULT 'unknown'::text NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT postimap_info_singleton_check CHECK (singleton)
);

CREATE TABLE public.sign_in_probes (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    key_holder_id uuid NOT NULL,
    key_id bytea NOT NULL,
    wrap_id text NOT NULL,
    wrapped bytea NOT NULL,
    request public.sealed,
    status text DEFAULT 'pending'::text NOT NULL,
    imap_result text,
    imap_error public.sealed,
    imap_error_class public.error_class,
    smtp_result text,
    smtp_error public.sealed,
    smtp_error_class public.error_class,
    dav_result text,
    dav_error public.sealed,
    dav_error_class public.error_class,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    started_at timestamp with time zone,
    finished_at timestamp with time zone,
    CONSTRAINT sign_in_probes_check CHECK (((imap_error IS NULL) = (imap_error_class IS NULL))),
    CONSTRAINT sign_in_probes_check1 CHECK (((smtp_error IS NULL) = (smtp_error_class IS NULL))),
    CONSTRAINT sign_in_probes_check2 CHECK (((dav_error IS NULL) = (dav_error_class IS NULL))),
    CONSTRAINT sign_in_probes_dav_result_check CHECK (((dav_result IS NULL) OR (dav_result ~ '^[a-z_]{1,40}$'::text))),
    CONSTRAINT sign_in_probes_imap_result_check CHECK (((imap_result IS NULL) OR (imap_result ~ '^[a-z_]{1,40}$'::text))),
    CONSTRAINT sign_in_probes_key_id_check CHECK ((octet_length(key_id) = 8)),
    CONSTRAINT sign_in_probes_request_while_pending CHECK (((request IS NOT NULL) OR (status <> 'pending'::text))),
    CONSTRAINT sign_in_probes_smtp_result_check CHECK (((smtp_result IS NULL) OR (smtp_result ~ '^[a-z_]{1,40}$'::text))),
    CONSTRAINT sign_in_probes_status_check CHECK ((status = ANY (ARRAY['pending'::text, 'running'::text, 'done'::text])))
);

CREATE TABLE public.sync_audit (
    id bigint NOT NULL,
    account_id uuid NOT NULL,
    direction text NOT NULL,
    action text NOT NULL,
    message_id uuid,
    folder_id uuid,
    detail public.sealed,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT sync_audit_direction_check CHECK ((direction = ANY (ARRAY['inbound'::text, 'outbound'::text, 'conflict'::text])))
);

ALTER TABLE public.sync_audit ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.sync_audit_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.sync_notifications (
    id bigint NOT NULL,
    account_id uuid NOT NULL,
    action text NOT NULL,
    message_id uuid,
    folder_id uuid,
    outbox_id uuid,
    error public.sealed,
    error_class public.error_class,
    detail public.sealed,
    acknowledged_at timestamp with time zone,
    reverted_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT sync_notifications_check CHECK (((error IS NULL) = (error_class IS NULL)))
);

ALTER TABLE public.sync_notifications ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.sync_notifications_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.sync_queue (
    id bigint NOT NULL,
    account_id uuid NOT NULL,
    message_id uuid,
    folder_id uuid,
    action text NOT NULL,
    payload jsonb DEFAULT '{}'::jsonb NOT NULL,
    status text DEFAULT 'pending'::text NOT NULL,
    attempts integer DEFAULT 0 NOT NULL,
    max_attempts integer DEFAULT 5 NOT NULL,
    error public.sealed,
    error_class public.error_class,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    processed_at timestamp with time zone,
    next_retry_at timestamp with time zone DEFAULT now(),
    CONSTRAINT sync_queue_action_check CHECK ((action = ANY (ARRAY['flag_add'::text, 'flag_remove'::text, 'move'::text, 'delete'::text, 'folder_create'::text, 'folder_delete'::text]))),
    CONSTRAINT sync_queue_check CHECK (((error IS NULL) = (error_class IS NULL))),
    CONSTRAINT sync_queue_status_check CHECK ((status = ANY (ARRAY['pending'::text, 'processing'::text, 'completed'::text, 'failed'::text, 'dead'::text])))
);

ALTER TABLE public.sync_queue ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.sync_queue_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.sync_state (
    account_id uuid NOT NULL,
    last_full_sync timestamp with time zone,
    last_incr_sync timestamp with time zone,
    sync_tier text,
    folders_synced integer DEFAULT 0 NOT NULL,
    folders_total integer DEFAULT 0 NOT NULL,
    messages_synced bigint DEFAULT 0 NOT NULL,
    error_count integer DEFAULT 0 NOT NULL,
    last_error public.sealed,
    last_error_class public.error_class,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT sync_state_check CHECK (((last_error IS NULL) = (last_error_class IS NULL))),
    CONSTRAINT sync_state_sync_tier_check CHECK ((sync_tier = ANY (ARRAY['qresync'::text, 'condstore'::text, 'full'::text])))
);

ALTER TABLE ONLY public.account_keys
    ADD CONSTRAINT account_keys_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.account_keys
    ADD CONSTRAINT account_keys_wrap_id_key UNIQUE (wrap_id);

ALTER TABLE ONLY public.accounts
    ADD CONSTRAINT accounts_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.attachments
    ADD CONSTRAINT attachments_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.dav_accounts
    ADD CONSTRAINT dav_accounts_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.dav_collections
    ADD CONSTRAINT dav_collections_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.dav_notifications
    ADD CONSTRAINT dav_notifications_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.dav_objects
    ADD CONSTRAINT dav_objects_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.dav_sync_queue
    ADD CONSTRAINT dav_sync_queue_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.folder_replays
    ADD CONSTRAINT folder_replays_pkey PRIMARY KEY (folder_id, msg_key);

ALTER TABLE ONLY public.folders
    ADD CONSTRAINT folders_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.journal_floors
    ADD CONSTRAINT journal_floors_pkey PRIMARY KEY (account_id);

ALTER TABLE ONLY public.journal
    ADD CONSTRAINT journal_pkey PRIMARY KEY (seq);

ALTER TABLE ONLY public.key_holders
    ADD CONSTRAINT key_holders_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.messages
    ADD CONSTRAINT messages_folder_id_imap_uid_unique UNIQUE (folder_id, imap_uid);

ALTER TABLE ONLY public.messages
    ADD CONSTRAINT messages_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.outbox_attachments
    ADD CONSTRAINT outbox_attachments_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.outbox
    ADD CONSTRAINT outbox_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.postimap_info
    ADD CONSTRAINT postimap_info_pkey PRIMARY KEY (singleton);

ALTER TABLE ONLY public.sign_in_probes
    ADD CONSTRAINT sign_in_probes_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.sync_audit
    ADD CONSTRAINT sync_audit_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.sync_notifications
    ADD CONSTRAINT sync_notifications_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.sync_queue
    ADD CONSTRAINT sync_queue_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.sync_state
    ADD CONSTRAINT sync_state_pkey PRIMARY KEY (account_id);

CREATE UNIQUE INDEX account_keys_current_unique ON public.account_keys USING btree (COALESCE(account_id, dav_account_id), purpose) WHERE (retired_at IS NULL);

CREATE UNIQUE INDEX account_keys_key_id_unique ON public.account_keys USING btree (key_id) WHERE (key_id IS NOT NULL);

CREATE UNIQUE INDEX dav_collections_account_id_href_unique ON public.dav_collections USING btree (account_id, href_hash) WHERE (deleted_at IS NULL);

CREATE UNIQUE INDEX dav_objects_collection_id_href_unique ON public.dav_objects USING btree (collection_id, href_hash) WHERE (href_hash IS NOT NULL);

CREATE UNIQUE INDEX dav_objects_collection_id_uid_unique ON public.dav_objects USING btree (collection_id, uid_hash) WHERE ((deleted_at IS NULL) AND (uid_hash IS NOT NULL));

CREATE UNIQUE INDEX folders_account_id_imap_name_unique ON public.folders USING btree (account_id, imap_name_hash) WHERE (deleted_at IS NULL);

CREATE INDEX idx_accounts_key_holder ON public.accounts USING btree (key_holder_id);

CREATE INDEX idx_att_message ON public.attachments USING btree (message_id);

CREATE INDEX idx_audit_account ON public.sync_audit USING btree (account_id, created_at DESC);

CREATE INDEX idx_dav_accounts_key_holder ON public.dav_accounts USING btree (key_holder_id);

CREATE INDEX idx_dav_collections_account ON public.dav_collections USING btree (account_id);

CREATE INDEX idx_dav_notifications_unacknowledged ON public.dav_notifications USING btree (account_id, created_at DESC) WHERE (acknowledged_at IS NULL);

CREATE INDEX idx_dav_objects_account_uid ON public.dav_objects USING btree (account_id, uid_hash) WHERE ((deleted_at IS NULL) AND (uid_hash IS NOT NULL));

CREATE INDEX idx_dav_objects_collection_dtstart ON public.dav_objects USING btree (collection_id, dtstart) WHERE ((deleted_at IS NULL) AND (kind = 'calendar'::text));

CREATE INDEX idx_dsq_object_status ON public.dav_sync_queue USING btree (object_id, status);

CREATE INDEX idx_dsq_pending ON public.dav_sync_queue USING btree (account_id, status, next_retry_at) WHERE (status = ANY (ARRAY['pending'::text, 'failed'::text]));

CREATE INDEX idx_folders_account ON public.folders USING btree (account_id);

CREATE INDEX idx_folders_mailbox_id ON public.folders USING btree (account_id, mailbox_id) WHERE (mailbox_id IS NOT NULL);

CREATE INDEX idx_journal_account ON public.journal USING btree (account_id, xid, seq);

CREATE INDEX idx_journal_at ON public.journal USING btree (at);

CREATE INDEX idx_msg_account ON public.messages USING btree (account_id);

CREATE INDEX idx_msg_folder_received_live ON public.messages USING btree (folder_id, received_at DESC) WHERE (expunged_at IS NULL);

CREATE INDEX idx_msg_folder_uid_live ON public.messages USING btree (folder_id, imap_uid) WHERE (expunged_at IS NULL);

CREATE INDEX idx_msg_key ON public.messages USING btree (account_id, msg_key);

CREATE INDEX idx_msg_message_id ON public.messages USING btree (account_id, message_id_hash) WHERE (message_id_hash IS NOT NULL);

CREATE INDEX idx_msg_thread ON public.messages USING btree (account_id, thread_id);

CREATE INDEX idx_notifications_unacknowledged ON public.sync_notifications USING btree (account_id, created_at DESC) WHERE (acknowledged_at IS NULL);

CREATE INDEX idx_outbox_att_outbox ON public.outbox_attachments USING btree (outbox_id);

CREATE INDEX idx_outbox_pending ON public.outbox USING btree (account_id, status, next_retry_at) WHERE (status = ANY (ARRAY['pending'::text, 'failed'::text]));

CREATE INDEX idx_outbox_to_clear ON public.outbox USING btree (updated_at) WHERE ((cleared_at IS NULL) AND (status = ANY (ARRAY['sent'::text, 'dead'::text])));

CREATE INDEX idx_sign_in_probes_pending ON public.sign_in_probes USING btree (created_at) WHERE (status = 'pending'::text);

CREATE INDEX idx_sq_message_status ON public.sync_queue USING btree (message_id, status);

CREATE INDEX idx_sq_pending ON public.sync_queue USING btree (account_id, status, next_retry_at) WHERE (status = ANY (ARRAY['pending'::text, 'failed'::text]));

CREATE TRIGGER account_keys_guard BEFORE DELETE ON public.account_keys FOR EACH ROW EXECUTE FUNCTION public.account_key_guard();

CREATE TRIGGER account_keys_notify AFTER INSERT OR DELETE OR UPDATE ON public.account_keys FOR EACH ROW EXECUTE FUNCTION public.notify_keys();

CREATE TRIGGER accounts_events AFTER INSERT OR DELETE OR UPDATE OF is_active, state, name, connection ON public.accounts FOR EACH ROW EXECUTE FUNCTION public.notify_account_event('account');

CREATE TRIGGER accounts_set_updated_at BEFORE UPDATE ON public.accounts FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

CREATE TRIGGER accounts_unchanged BEFORE UPDATE ON public.accounts FOR EACH ROW EXECUTE FUNCTION suppress_redundant_updates_trigger();

CREATE TRIGGER attachments_unchanged BEFORE UPDATE ON public.attachments FOR EACH ROW EXECUTE FUNCTION suppress_redundant_updates_trigger();

CREATE TRIGGER dav_accounts_events AFTER INSERT OR DELETE OR UPDATE OF is_active, state, name, connection ON public.dav_accounts FOR EACH ROW EXECUTE FUNCTION public.notify_account_event('dav_account');

CREATE TRIGGER dav_accounts_set_updated_at BEFORE UPDATE ON public.dav_accounts FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

CREATE TRIGGER dav_accounts_unchanged BEFORE UPDATE ON public.dav_accounts FOR EACH ROW EXECUTE FUNCTION suppress_redundant_updates_trigger();

CREATE TRIGGER dav_collection_create AFTER INSERT ON public.dav_collections FOR EACH ROW EXECUTE FUNCTION public.trg_dav_collection_create();

CREATE TRIGGER dav_collection_delete AFTER UPDATE OF deleted_at ON public.dav_collections FOR EACH ROW EXECUTE FUNCTION public.trg_dav_collection_delete();

CREATE TRIGGER dav_collection_props AFTER UPDATE OF display_name, color, description ON public.dav_collections FOR EACH ROW EXECUTE FUNCTION public.trg_dav_collection_props();

CREATE TRIGGER dav_collections_events AFTER INSERT OR DELETE OR UPDATE OF display_name, color, deleted_at, initial_sync_done, sync_error_class, read_only, backfill_total ON public.dav_collections FOR EACH ROW EXECUTE FUNCTION public.notify_dav_collection_event();

CREATE TRIGGER dav_collections_set_updated_at BEFORE UPDATE ON public.dav_collections FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

CREATE TRIGGER dav_collections_unchanged BEFORE UPDATE ON public.dav_collections FOR EACH ROW EXECUTE FUNCTION suppress_redundant_updates_trigger();

CREATE TRIGGER dav_notifications_events AFTER INSERT ON public.dav_notifications FOR EACH ROW EXECUTE FUNCTION public.notify_dav_notification_event();

CREATE TRIGGER dav_object_counts AFTER INSERT OR DELETE OR UPDATE OF collection_id, deleted_at ON public.dav_objects FOR EACH ROW EXECUTE FUNCTION public.trg_dav_collection_counts();

CREATE TRIGGER dav_object_delete AFTER UPDATE OF deleted_at ON public.dav_objects FOR EACH ROW EXECUTE FUNCTION public.trg_dav_object_delete();

CREATE TRIGGER dav_object_move BEFORE UPDATE OF collection_id ON public.dav_objects FOR EACH ROW EXECUTE FUNCTION public.trg_dav_object_move();

CREATE TRIGGER dav_object_put AFTER INSERT OR UPDATE OF data_digest ON public.dav_objects FOR EACH ROW EXECUTE FUNCTION public.trg_dav_object_put();

CREATE TRIGGER dav_object_same_data BEFORE UPDATE OF data ON public.dav_objects FOR EACH ROW EXECUTE FUNCTION public.trg_dav_object_same_data();

CREATE TRIGGER dav_object_set_kind BEFORE INSERT ON public.dav_objects FOR EACH ROW EXECUTE FUNCTION public.trg_dav_object_set_kind();

CREATE TRIGGER dav_objects_events AFTER INSERT OR DELETE OR UPDATE OF data_digest, collection_id, deleted_at, etag, envelope, dtstart, dtend, status ON public.dav_objects FOR EACH ROW EXECUTE FUNCTION public.notify_dav_object_event();

CREATE TRIGGER dav_objects_set_updated_at BEFORE UPDATE ON public.dav_objects FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

CREATE TRIGGER dav_objects_unchanged BEFORE UPDATE ON public.dav_objects FOR EACH ROW EXECUTE FUNCTION suppress_redundant_updates_trigger();

CREATE TRIGGER folder_create_enqueue AFTER INSERT ON public.folders FOR EACH ROW EXECUTE FUNCTION public.trg_folder_create();

CREATE TRIGGER folder_delete_enqueue AFTER UPDATE OF deleted_at ON public.folders FOR EACH ROW EXECUTE FUNCTION public.trg_folder_delete();

CREATE TRIGGER folders_events AFTER INSERT OR DELETE OR UPDATE OF imap_name_hash, display_name, special_use, deleted_at, initial_sync_done, backfill_total ON public.folders FOR EACH ROW EXECUTE FUNCTION public.notify_folder_event();

CREATE TRIGGER folders_set_updated_at BEFORE UPDATE ON public.folders FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

CREATE TRIGGER folders_unchanged BEFORE UPDATE ON public.folders FOR EACH ROW EXECUTE FUNCTION suppress_redundant_updates_trigger();

CREATE TRIGGER key_holders_guard BEFORE UPDATE ON public.key_holders FOR EACH ROW EXECUTE FUNCTION public.key_holder_guard();

CREATE TRIGGER key_holders_notify AFTER INSERT OR DELETE OR UPDATE ON public.key_holders FOR EACH ROW EXECUTE FUNCTION public.notify_keys();

CREATE TRIGGER message_expunge AFTER UPDATE OF expunged_at ON public.messages FOR EACH ROW EXECUTE FUNCTION public.trg_message_expunge();

CREATE TRIGGER message_flag_change AFTER UPDATE OF is_seen, is_flagged, is_answered, is_draft, is_deleted, keywords_hashes ON public.messages FOR EACH ROW EXECUTE FUNCTION public.trg_message_flag_change();

CREATE TRIGGER message_folder_counts AFTER INSERT OR DELETE OR UPDATE OF folder_id, is_seen, expunged_at ON public.messages FOR EACH ROW EXECUTE FUNCTION public.trg_folder_counts();

CREATE TRIGGER message_move AFTER UPDATE OF folder_id ON public.messages FOR EACH ROW EXECUTE FUNCTION public.trg_message_move();

CREATE TRIGGER messages_events AFTER INSERT OR DELETE OR UPDATE OF is_seen, is_flagged, is_answered, is_draft, is_deleted, keywords_hashes, folder_id, imap_uid, expunged_at, envelope, received_at ON public.messages FOR EACH ROW EXECUTE FUNCTION public.notify_message_event();

CREATE TRIGGER messages_set_updated_at BEFORE UPDATE ON public.messages FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

CREATE TRIGGER messages_unchanged BEFORE UPDATE ON public.messages FOR EACH ROW EXECUTE FUNCTION suppress_redundant_updates_trigger();

CREATE TRIGGER notifications_events AFTER INSERT ON public.sync_notifications FOR EACH ROW EXECUTE FUNCTION public.notify_notification_event();

CREATE TRIGGER outbox_events AFTER INSERT OR DELETE OR UPDATE OF status ON public.outbox FOR EACH ROW EXECUTE FUNCTION public.notify_outbox_event();

CREATE TRIGGER outbox_set_updated_at BEFORE UPDATE ON public.outbox FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

CREATE TRIGGER outbox_unchanged BEFORE UPDATE ON public.outbox FOR EACH ROW EXECUTE FUNCTION suppress_redundant_updates_trigger();

CREATE TRIGGER sign_in_probes_notify AFTER INSERT OR UPDATE OF status ON public.sign_in_probes FOR EACH ROW WHEN ((new.status = ANY (ARRAY['pending'::text, 'done'::text]))) EXECUTE FUNCTION public.notify_sign_in_probe();

CREATE TRIGGER trg_dav_sync_queue_notify AFTER INSERT ON public.dav_sync_queue FOR EACH ROW EXECUTE FUNCTION public.notify_dav_sync_queue_insert();

CREATE TRIGGER trg_outbox_notify AFTER INSERT ON public.outbox FOR EACH ROW EXECUTE FUNCTION public.notify_outbox_insert();

CREATE TRIGGER trg_sync_queue_notify AFTER INSERT ON public.sync_queue FOR EACH ROW EXECUTE FUNCTION public.notify_sync_queue_insert();

ALTER TABLE ONLY public.account_keys
    ADD CONSTRAINT account_keys_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.accounts(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.account_keys
    ADD CONSTRAINT account_keys_dav_account_id_fkey FOREIGN KEY (dav_account_id) REFERENCES public.dav_accounts(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.accounts
    ADD CONSTRAINT accounts_key_holder_id_fkey FOREIGN KEY (key_holder_id) REFERENCES public.key_holders(id);

ALTER TABLE ONLY public.attachments
    ADD CONSTRAINT attachments_message_id_fkey FOREIGN KEY (message_id) REFERENCES public.messages(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.dav_accounts
    ADD CONSTRAINT dav_accounts_key_holder_id_fkey FOREIGN KEY (key_holder_id) REFERENCES public.key_holders(id);

ALTER TABLE ONLY public.dav_collections
    ADD CONSTRAINT dav_collections_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.dav_accounts(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.dav_notifications
    ADD CONSTRAINT dav_notifications_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.dav_accounts(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.dav_notifications
    ADD CONSTRAINT dav_notifications_collection_id_fkey FOREIGN KEY (collection_id) REFERENCES public.dav_collections(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.dav_notifications
    ADD CONSTRAINT dav_notifications_object_id_fkey FOREIGN KEY (object_id) REFERENCES public.dav_objects(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.dav_objects
    ADD CONSTRAINT dav_objects_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.dav_accounts(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.dav_objects
    ADD CONSTRAINT dav_objects_collection_id_fkey FOREIGN KEY (collection_id) REFERENCES public.dav_collections(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.dav_sync_queue
    ADD CONSTRAINT dav_sync_queue_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.dav_accounts(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.dav_sync_queue
    ADD CONSTRAINT dav_sync_queue_collection_id_fkey FOREIGN KEY (collection_id) REFERENCES public.dav_collections(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.dav_sync_queue
    ADD CONSTRAINT dav_sync_queue_object_id_fkey FOREIGN KEY (object_id) REFERENCES public.dav_objects(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.folder_replays
    ADD CONSTRAINT folder_replays_folder_id_fkey FOREIGN KEY (folder_id) REFERENCES public.folders(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.folders
    ADD CONSTRAINT folders_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.accounts(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.messages
    ADD CONSTRAINT messages_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.accounts(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.messages
    ADD CONSTRAINT messages_folder_id_fkey FOREIGN KEY (folder_id) REFERENCES public.folders(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.outbox
    ADD CONSTRAINT outbox_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.accounts(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.outbox_attachments
    ADD CONSTRAINT outbox_attachments_outbox_id_fkey FOREIGN KEY (outbox_id) REFERENCES public.outbox(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.outbox
    ADD CONSTRAINT outbox_replaces_message_id_fkey FOREIGN KEY (replaces_message_id) REFERENCES public.messages(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.outbox
    ADD CONSTRAINT outbox_target_folder_id_fkey FOREIGN KEY (target_folder_id) REFERENCES public.folders(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.sign_in_probes
    ADD CONSTRAINT sign_in_probes_key_holder_id_fkey FOREIGN KEY (key_holder_id) REFERENCES public.key_holders(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.sync_audit
    ADD CONSTRAINT sync_audit_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.accounts(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.sync_notifications
    ADD CONSTRAINT sync_notifications_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.accounts(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.sync_notifications
    ADD CONSTRAINT sync_notifications_folder_id_fkey FOREIGN KEY (folder_id) REFERENCES public.folders(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.sync_notifications
    ADD CONSTRAINT sync_notifications_message_id_fkey FOREIGN KEY (message_id) REFERENCES public.messages(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.sync_notifications
    ADD CONSTRAINT sync_notifications_outbox_id_fkey FOREIGN KEY (outbox_id) REFERENCES public.outbox(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.sync_queue
    ADD CONSTRAINT sync_queue_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.accounts(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.sync_queue
    ADD CONSTRAINT sync_queue_folder_id_fkey FOREIGN KEY (folder_id) REFERENCES public.folders(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.sync_queue
    ADD CONSTRAINT sync_queue_message_id_fkey FOREIGN KEY (message_id) REFERENCES public.messages(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.sync_state
    ADD CONSTRAINT sync_state_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.accounts(id) ON DELETE CASCADE;

GRANT USAGE ON SCHEMA public TO postimap_app;

GRANT SELECT ON TABLE public.journal TO postimap_app;

GRANT ALL ON FUNCTION public.journal_after(of_account uuid, after_xid bigint, after_seq bigint, max_lines integer) TO postimap_app;

GRANT ALL ON FUNCTION public.journal_cursor_state(of_account uuid, at_xid bigint, at_seq bigint, at_tag integer) TO postimap_app;

REVOKE ALL ON FUNCTION public.journal_emit(of_account uuid, of_type text, of_op text, of_row text, container uuid, old_container uuid, changed_columns text[], key public.blind_hash, extra jsonb) FROM PUBLIC;

GRANT ALL ON FUNCTION public.journal_now(OUT xid bigint, OUT seq bigint) TO postimap_app;

REVOKE ALL ON FUNCTION public.journal_purge(older_than timestamp with time zone) FROM PUBLIC;

GRANT SELECT,DELETE ON TABLE public.account_keys TO postimap_app;

GRANT INSERT(id) ON TABLE public.account_keys TO postimap_app;

GRANT INSERT(account_id) ON TABLE public.account_keys TO postimap_app;

GRANT INSERT(dav_account_id) ON TABLE public.account_keys TO postimap_app;

GRANT INSERT(purpose) ON TABLE public.account_keys TO postimap_app;

GRANT INSERT(key_id) ON TABLE public.account_keys TO postimap_app;

GRANT INSERT(wrap_id) ON TABLE public.account_keys TO postimap_app;

GRANT INSERT(wrapped),UPDATE(wrapped) ON TABLE public.account_keys TO postimap_app;

GRANT UPDATE(retired_at) ON TABLE public.account_keys TO postimap_app;

GRANT SELECT,DELETE ON TABLE public.accounts TO postimap_app;

GRANT INSERT(id) ON TABLE public.accounts TO postimap_app;

GRANT INSERT(key_holder_id) ON TABLE public.accounts TO postimap_app;

GRANT INSERT(name),UPDATE(name) ON TABLE public.accounts TO postimap_app;

GRANT INSERT(connection),UPDATE(connection) ON TABLE public.accounts TO postimap_app;

GRANT INSERT(is_active),UPDATE(is_active) ON TABLE public.accounts TO postimap_app;

GRANT SELECT ON TABLE public.attachments TO postimap_app;

GRANT SELECT,DELETE ON TABLE public.dav_accounts TO postimap_app;

GRANT INSERT(id) ON TABLE public.dav_accounts TO postimap_app;

GRANT INSERT(key_holder_id) ON TABLE public.dav_accounts TO postimap_app;

GRANT INSERT(name),UPDATE(name) ON TABLE public.dav_accounts TO postimap_app;

GRANT INSERT(connection),UPDATE(connection) ON TABLE public.dav_accounts TO postimap_app;

GRANT INSERT(is_active),UPDATE(is_active) ON TABLE public.dav_accounts TO postimap_app;

GRANT SELECT ON TABLE public.dav_collections TO postimap_app;

GRANT INSERT(id) ON TABLE public.dav_collections TO postimap_app;

GRANT INSERT(account_id) ON TABLE public.dav_collections TO postimap_app;

GRANT INSERT(kind) ON TABLE public.dav_collections TO postimap_app;

GRANT INSERT(slug) ON TABLE public.dav_collections TO postimap_app;

GRANT INSERT(display_name),UPDATE(display_name) ON TABLE public.dav_collections TO postimap_app;

GRANT INSERT(color),UPDATE(color) ON TABLE public.dav_collections TO postimap_app;

GRANT INSERT(description),UPDATE(description) ON TABLE public.dav_collections TO postimap_app;

GRANT UPDATE(deleted_at) ON TABLE public.dav_collections TO postimap_app;

GRANT SELECT ON TABLE public.dav_notifications TO postimap_app;

GRANT UPDATE(acknowledged_at) ON TABLE public.dav_notifications TO postimap_app;

GRANT SELECT ON TABLE public.dav_objects TO postimap_app;

GRANT INSERT(id) ON TABLE public.dav_objects TO postimap_app;

GRANT INSERT(account_id) ON TABLE public.dav_objects TO postimap_app;

GRANT INSERT(collection_id),UPDATE(collection_id) ON TABLE public.dav_objects TO postimap_app;

GRANT INSERT(data),UPDATE(data) ON TABLE public.dav_objects TO postimap_app;

GRANT INSERT(data_digest),UPDATE(data_digest) ON TABLE public.dav_objects TO postimap_app;

GRANT UPDATE(deleted_at) ON TABLE public.dav_objects TO postimap_app;

GRANT SELECT ON TABLE public.folders TO postimap_app;

GRANT INSERT(account_id) ON TABLE public.folders TO postimap_app;

GRANT INSERT(imap_name) ON TABLE public.folders TO postimap_app;

GRANT INSERT(imap_name_hash) ON TABLE public.folders TO postimap_app;

GRANT INSERT(display_name),UPDATE(display_name) ON TABLE public.folders TO postimap_app;

GRANT UPDATE(idle_requested) ON TABLE public.folders TO postimap_app;

GRANT UPDATE(deleted_at) ON TABLE public.folders TO postimap_app;

GRANT SELECT ON TABLE public.journal_floors TO postimap_app;

GRANT SELECT,DELETE ON TABLE public.key_holders TO postimap_app;

GRANT INSERT(id) ON TABLE public.key_holders TO postimap_app;

GRANT INSERT(generation),UPDATE(generation) ON TABLE public.key_holders TO postimap_app;

GRANT INSERT(key_id),UPDATE(key_id) ON TABLE public.key_holders TO postimap_app;

GRANT SELECT ON TABLE public.messages TO postimap_app;

GRANT UPDATE(folder_id) ON TABLE public.messages TO postimap_app;

GRANT UPDATE(imap_uid) ON TABLE public.messages TO postimap_app;

GRANT UPDATE(is_seen) ON TABLE public.messages TO postimap_app;

GRANT UPDATE(is_flagged) ON TABLE public.messages TO postimap_app;

GRANT UPDATE(is_answered) ON TABLE public.messages TO postimap_app;

GRANT UPDATE(is_draft) ON TABLE public.messages TO postimap_app;

GRANT UPDATE(is_deleted) ON TABLE public.messages TO postimap_app;

GRANT UPDATE(keywords) ON TABLE public.messages TO postimap_app;

GRANT UPDATE(keywords_hashes) ON TABLE public.messages TO postimap_app;

GRANT UPDATE(expunged_at) ON TABLE public.messages TO postimap_app;

GRANT SELECT ON TABLE public.outbox TO postimap_app;

GRANT INSERT(id) ON TABLE public.outbox TO postimap_app;

GRANT INSERT(account_id) ON TABLE public.outbox TO postimap_app;

GRANT INSERT(kind) ON TABLE public.outbox TO postimap_app;

GRANT INSERT(draft) ON TABLE public.outbox TO postimap_app;

GRANT INSERT(raw_source) ON TABLE public.outbox TO postimap_app;

GRANT INSERT(target_folder_id) ON TABLE public.outbox TO postimap_app;

GRANT INSERT(internal_date) ON TABLE public.outbox TO postimap_app;

GRANT INSERT(replaces_message_id) ON TABLE public.outbox TO postimap_app;

GRANT INSERT(max_attempts) ON TABLE public.outbox TO postimap_app;

GRANT SELECT ON TABLE public.outbox_attachments TO postimap_app;

GRANT INSERT(id) ON TABLE public.outbox_attachments TO postimap_app;

GRANT INSERT(outbox_id) ON TABLE public.outbox_attachments TO postimap_app;

GRANT INSERT(meta) ON TABLE public.outbox_attachments TO postimap_app;

GRANT INSERT(data) ON TABLE public.outbox_attachments TO postimap_app;

GRANT SELECT ON TABLE public.postimap_info TO postimap_app;

GRANT DELETE ON TABLE public.sign_in_probes TO postimap_app;

GRANT SELECT(id),INSERT(id) ON TABLE public.sign_in_probes TO postimap_app;

GRANT SELECT(key_holder_id),INSERT(key_holder_id) ON TABLE public.sign_in_probes TO postimap_app;

GRANT INSERT(key_id) ON TABLE public.sign_in_probes TO postimap_app;

GRANT INSERT(wrap_id) ON TABLE public.sign_in_probes TO postimap_app;

GRANT INSERT(wrapped) ON TABLE public.sign_in_probes TO postimap_app;

GRANT INSERT(request) ON TABLE public.sign_in_probes TO postimap_app;

GRANT SELECT(status) ON TABLE public.sign_in_probes TO postimap_app;

GRANT SELECT(imap_result) ON TABLE public.sign_in_probes TO postimap_app;

GRANT SELECT(imap_error) ON TABLE public.sign_in_probes TO postimap_app;

GRANT SELECT(imap_error_class) ON TABLE public.sign_in_probes TO postimap_app;

GRANT SELECT(smtp_result) ON TABLE public.sign_in_probes TO postimap_app;

GRANT SELECT(smtp_error) ON TABLE public.sign_in_probes TO postimap_app;

GRANT SELECT(smtp_error_class) ON TABLE public.sign_in_probes TO postimap_app;

GRANT SELECT(dav_result) ON TABLE public.sign_in_probes TO postimap_app;

GRANT SELECT(dav_error) ON TABLE public.sign_in_probes TO postimap_app;

GRANT SELECT(dav_error_class) ON TABLE public.sign_in_probes TO postimap_app;

GRANT SELECT(created_at) ON TABLE public.sign_in_probes TO postimap_app;

GRANT SELECT(started_at) ON TABLE public.sign_in_probes TO postimap_app;

GRANT SELECT(finished_at) ON TABLE public.sign_in_probes TO postimap_app;

GRANT SELECT ON TABLE public.sync_audit TO postimap_app;

GRANT SELECT ON TABLE public.sync_notifications TO postimap_app;

GRANT UPDATE(acknowledged_at) ON TABLE public.sync_notifications TO postimap_app;

GRANT SELECT ON TABLE public.sync_state TO postimap_app;
