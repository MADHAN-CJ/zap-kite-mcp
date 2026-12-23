-- The address a watcher was created on: 'main' or 'muse'. Watchers created on the second
-- address run without saved files.
ALTER TABLE watchers ADD COLUMN origin text NOT NULL DEFAULT 'main';
