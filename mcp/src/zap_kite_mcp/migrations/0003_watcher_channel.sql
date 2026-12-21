-- Which data source a watcher's script runs against. Existing watchers were all created on
-- the Zerodha (Kite) source.
ALTER TABLE watchers ADD COLUMN channel text NOT NULL DEFAULT 'kite';
