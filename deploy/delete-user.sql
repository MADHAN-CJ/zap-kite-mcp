-- Delete one user's data from the database: the MCP's tables and, if present, the web app's
-- (schema eve). Run as the database admin. Without apply=yes everything is rolled back, so the
-- first run only shows what would go:
--
--   psql "<admin url>" -v email=person@example.com -f delete-user.sql
--   psql "<admin url>" -v email=person@example.com -v apply=yes -f delete-user.sql
--
-- The MCP's tables are in schema prod; pass -v schema=... for another one. Files on the server
-- and copies at other companies are separate steps.
\set ON_ERROR_STOP on
\if :{?schema} \else \set schema prod \endif
\if :{?apply} \else \set apply no \endif
\if :{?email} \else \echo 'Pass -v email=...' \quit \endif

BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';
SELECT set_config('search_path', :'schema', true), set_config('del.email', lower(trim(:'email')), true) \g /dev/null

CREATE TEMP TABLE deleted (what text, rows bigint) ON COMMIT DROP;

DO $$
DECLARE
  mail text := current_setting('del.email');
  uid uuid;
  has_eve boolean := to_regclass('eve.threads') IS NOT NULL;
  t record;
  n bigint;
BEGIN
  SELECT id INTO uid FROM users WHERE email = mail FOR UPDATE;
  IF uid IS NULL THEN RAISE EXCEPTION 'No user with this email address.'; END IF;
  INSERT INTO pg_temp.deleted VALUES ('user id ' || uid, NULL);

  -- Rows that go with the user row, counted before they disappear.
  FOR t IN
    SELECT c.conrelid::regclass AS tab, a.attname AS col FROM pg_constraint c
    JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]
    WHERE c.contype = 'f' AND c.confrelid = 'users'::regclass ORDER BY 1
  LOOP
    EXECUTE format('SELECT count(*) FROM %s WHERE %I = $1', t.tab, t.col) INTO n USING uid;
    INSERT INTO pg_temp.deleted VALUES (t.tab::text, n);
  END LOOP;

  -- Rows without a foreign key.
  IF has_eve THEN
    INSERT INTO pg_temp.deleted
      SELECT 'chat session to erase at the agent runtime: ' || eve_session_id, NULL
      FROM (SELECT eve_session_id FROM eve.threads WHERE user_id = uid
            UNION SELECT eve_session_id FROM eve.session_context WHERE user_id = uid) s;
    DELETE FROM eve.watcher_observations
      WHERE watcher_id IN (SELECT id FROM watchers WHERE user_id = uid
                           UNION SELECT watcher_id FROM eve.watcher_links WHERE user_id = uid
                           UNION SELECT subject_id FROM eve.notification_jobs
                             WHERE user_id = uid AND kind LIKE 'watcher-%');
    GET DIAGNOSTICS n = ROW_COUNT;
    INSERT INTO pg_temp.deleted VALUES ('eve.watcher_observations', n);
    DELETE FROM eve.session_context WHERE user_id = uid;
    GET DIAGNOSTICS n = ROW_COUNT;
    INSERT INTO pg_temp.deleted VALUES ('eve.session_context', n);
  END IF;
  DELETE FROM oauth_tokens WHERE data->>'subject' = uid::text;
  GET DIAGNOSTICS n = ROW_COUNT;
  INSERT INTO pg_temp.deleted VALUES ('oauth_tokens', n);
  DELETE FROM oauth_codes WHERE data->>'subject' = uid::text;
  GET DIAGNOSTICS n = ROW_COUNT;
  INSERT INTO pg_temp.deleted VALUES ('oauth_codes', n);
  DELETE FROM oauth_txns WHERE email = mail;
  GET DIAGNOSTICS n = ROW_COUNT;
  INSERT INTO pg_temp.deleted VALUES ('oauth_txns', n);
  DELETE FROM otps WHERE email = mail;
  GET DIAGNOSTICS n = ROW_COUNT;
  INSERT INTO pg_temp.deleted VALUES ('otps', n);

  DELETE FROM users WHERE id = uid;
END $$;

SELECT what, rows FROM deleted;
SELECT :'apply' = 'yes' AS really \gset
\if :really
  COMMIT;
  \echo 'Deleted.'
\else
  ROLLBACK;
  \echo 'Preview only, nothing was deleted. Add -v apply=yes to delete.'
\endif
