-- Four trust levels, and the sender address kept with the episode.
--
-- `user` was doing double duty: Andrii's own words and anything an agent wrote. The ledger now has a separate
-- `agent` level, so an agent summary is visible as such and cannot pass for his words. `known` still means an
-- address in `identities` or an authenticated institutional sender; `unverified` is everything else.
--
-- Episodes did not keep the sender address, so a later audit could not re-derive the trust. `address` (lowercase)
-- and `auth` (the ingest's authentication result, e.g. 'dkim=pass dmarc=pass') are stored with the episode and are
-- as immutable as what was said.
--
-- SQLite cannot alter a CHECK constraint in place, so this migration rebuilds `episodes`. It copies the old rows
-- to a plain table, drops `episodes`, creates the new table under the same name, and copies the rows back. A
-- rename would re-parse other triggers that name `episodes` while the name does not exist. The runner turns
-- foreign-key enforcement off around migrations and runs `PRAGMA foreign_key_check` afterwards, so the drop does
-- not cascade into `episode_items`.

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
  confidence TEXT
    CONSTRAINT "episode confidence must be NULL, low, or high"
    CHECK (confidence IS NULL OR confidence IN ('low', 'high')),
  uri        TEXT,
  actor      TEXT,
  address    TEXT
    CONSTRAINT "episode address must be lowercase, trimmed, and not blank"
    CHECK (address IS NULL OR (length(address) > 0 AND address = lower(trim(address)))),
  auth       TEXT,
  sent       INTEGER NOT NULL DEFAULT 0
    CONSTRAINT "episode sent must be 0 or 1"
    CHECK (sent IN (0, 1)),
  trust      TEXT NOT NULL DEFAULT 'unverified'
    CONSTRAINT "episode trust must be user, agent, known, or unverified"
    CHECK (trust IN ('user', 'agent', 'known', 'unverified'))
) STRICT;

INSERT INTO episodes (id, at, kind, source, context, detail, confidence, uri, actor, trust)
SELECT id, at, kind, source, context, detail, confidence, uri, actor, trust FROM episodes_copy;

DROP TABLE episodes_copy;

CREATE INDEX IF NOT EXISTS idx_episodes_at ON episodes(at, id);
CREATE INDEX IF NOT EXISTS idx_episodes_kind_at ON episodes(kind, at);
CREATE INDEX IF NOT EXISTS idx_episodes_address ON episodes(address);

CREATE TRIGGER trg_episodes_append_only_del
BEFORE DELETE ON episodes
BEGIN
  SELECT RAISE(ABORT, 'episodes are append-only: record a correcting episode instead of deleting');
END;

-- `trust` and `confidence` may change later (a sender is confirmed, an agent claim is verified); what was said,
-- who said it, and how it arrived may not.
CREATE TRIGGER trg_episodes_append_only_upd
BEFORE UPDATE OF id, at, kind, source, context, detail, actor, uri, address, auth, sent ON episodes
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

CREATE TRIGGER trg_episodes_fts_au AFTER UPDATE OF context, detail, actor, source ON episodes BEGIN
  INSERT INTO episodes_fts(episodes_fts, rowid, context, detail, actor, source)
  VALUES ('delete', old.id, old.context, old.detail, COALESCE(old.actor, ''), old.source);
  INSERT INTO episodes_fts(rowid, context, detail, actor, source)
  VALUES (new.id, new.context, new.detail, COALESCE(new.actor, ''), new.source);
END;

INSERT INTO episodes_fts(episodes_fts) VALUES ('rebuild');
