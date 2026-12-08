-- Drop the trust machinery. Who said something is already on the episode (`source`, `actor`, `address`); a
-- separate trust stamp, the authentication summary and the Sent flag that fed it, and the identities table that
-- decided it only added a second, often wrong, answer to the same question. `confidence` goes too: 282 rows said
-- `high`, 4 said `low`, and nothing read it.
--
-- Same rebuild as 007: copy, drop, create, copy back, with foreign-key enforcement off around the script.

DROP VIEW IF EXISTS v_wake_episodes;

DROP TRIGGER IF EXISTS trg_episodes_append_only_del;
DROP TRIGGER IF EXISTS trg_episodes_append_only_upd;
DROP TRIGGER IF EXISTS trg_episodes_fts_ai;
DROP TRIGGER IF EXISTS trg_episodes_fts_ad;
DROP TRIGGER IF EXISTS trg_episodes_fts_au;

DROP TABLE IF EXISTS episodes_copy;
CREATE TABLE episodes_copy AS SELECT * FROM episodes;
DROP TABLE episodes;

CREATE TABLE episodes (
  id         INTEGER PRIMARY KEY,
  at         TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
  kind       TEXT NOT NULL
    CONSTRAINT "episode kind must be valid"
    CHECK (kind IN ('note', 'decision', 'exposure', 'assisted', 'partial', 'miss', 'recall', 'transfer', 'sleep')),
  source     TEXT NOT NULL DEFAULT 'assistant'
    CONSTRAINT "episode source must not be blank"
    CHECK (length(trim(source)) > 0),
  context    TEXT NOT NULL DEFAULT '',
  detail     TEXT NOT NULL DEFAULT '',
  uri        TEXT,
  actor      TEXT,
  address    TEXT
    CONSTRAINT "episode address must be lowercase, trimmed, and not blank"
    CHECK (address IS NULL OR (length(address) > 0 AND address = lower(trim(address))))
) STRICT;

INSERT INTO episodes (id, at, kind, source, context, detail, uri, actor, address)
SELECT id, at, kind, source, context, detail, uri, actor, address FROM episodes_copy;

DROP TABLE episodes_copy;
DROP TABLE IF EXISTS identities;

CREATE INDEX IF NOT EXISTS idx_episodes_at ON episodes(at, id);
CREATE INDEX IF NOT EXISTS idx_episodes_kind_at ON episodes(kind, at);
CREATE INDEX IF NOT EXISTS idx_episodes_address ON episodes(address);

CREATE TRIGGER trg_episodes_append_only_del
BEFORE DELETE ON episodes
BEGIN
  SELECT RAISE(ABORT, 'episodes are append-only: record a correcting episode instead of deleting');
END;

CREATE TRIGGER trg_episodes_append_only_upd
BEFORE UPDATE ON episodes
BEGIN
  SELECT RAISE(ABORT, 'episodes are append-only: record a correcting episode instead of editing');
END;

CREATE TRIGGER trg_episodes_fts_ai AFTER INSERT ON episodes BEGIN
  INSERT INTO episodes_fts(rowid, context, detail, actor, source)
  VALUES (new.id, new.context, new.detail, COALESCE(new.actor, ''), new.source);
END;

CREATE TRIGGER trg_episodes_fts_ad AFTER DELETE ON episodes BEGIN
  INSERT INTO episodes_fts(episodes_fts, rowid, context, detail, actor, source)
  VALUES ('delete', old.id, old.context, old.detail, COALESCE(old.actor, ''), old.source);
END;

INSERT INTO episodes_fts(episodes_fts) VALUES ('rebuild');
