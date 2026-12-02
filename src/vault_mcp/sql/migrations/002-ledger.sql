-- Ledger. The record is the append-only table of episodes, each stamped with how far its source can be trusted.
-- Open loops replace cues. Item pages keep every earlier version and know which episode they are current to.
-- The always-on agent gets its notes and an outbox.

-- 1. Episodes: who said it and how far that source can be trusted.
ALTER TABLE episodes ADD COLUMN actor TEXT;
ALTER TABLE episodes ADD COLUMN trust TEXT NOT NULL DEFAULT 'unverified'
  CONSTRAINT "episode trust must be user, known, or unverified"
  CHECK (trust IN ('user', 'known', 'unverified'));
-- Everything recorded so far came from Andrii's own sessions or from correspondence he keeps.
UPDATE episodes SET trust = CASE
  WHEN source IN ('user', 'assistant', 'session', 'calendar', 'tutor') THEN 'user' ELSE 'known' END;

CREATE TRIGGER trg_episodes_append_only_del
BEFORE DELETE ON episodes
BEGIN
  SELECT RAISE(ABORT, 'episodes are append-only: record a correcting episode instead of deleting');
END;

-- Trust and confidence may change later (a sender is confirmed); what was said may not.
CREATE TRIGGER trg_episodes_append_only_upd
BEFORE UPDATE OF id, at, kind, source, context, detail, actor, uri ON episodes
BEGIN
  SELECT RAISE(ABORT, 'episodes are append-only: record a correcting episode instead of editing');
END;

-- 2. Who a sender is. An address is an email address, phone number or chat id, lowercased.
CREATE TABLE identities (
  address    TEXT PRIMARY KEY
    CONSTRAINT "identity address must be lowercase and not blank"
    CHECK (length(trim(address)) > 0 AND address = lower(address)),
  item_id    TEXT REFERENCES items(id) ON UPDATE CASCADE ON DELETE SET NULL,
  trust      TEXT NOT NULL DEFAULT 'known'
    CONSTRAINT "identity trust must be user, known, or unverified"
    CHECK (trust IN ('user', 'known', 'unverified')),
  note       TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
) STRICT;

-- 3. Open loops: everything that is waiting on someone or on a date.
CREATE TABLE loops (
  id              INTEGER PRIMARY KEY,
  kind            TEXT NOT NULL DEFAULT 'reminder'
    CONSTRAINT "loop kind must be reminder, commitment, waiting_on, deadline, open_question, or standing_rule"
    CHECK (kind IN ('reminder', 'commitment', 'waiting_on', 'deadline', 'open_question', 'standing_rule')),
  text            TEXT NOT NULL
    CONSTRAINT "loop text must not be blank"
    CHECK (length(trim(text)) > 0),
  item_id         TEXT REFERENCES items(id) ON UPDATE CASCADE ON DELETE SET NULL,
  counterparty_id TEXT REFERENCES items(id) ON UPDATE CASCADE ON DELETE SET NULL,
  due_at          TEXT,
  remind_at       TEXT,
  status          TEXT NOT NULL DEFAULT 'open'
    CONSTRAINT "loop status must be open, done, or dropped"
    CHECK (status IN ('open', 'done', 'dropped')),
  episode_id      INTEGER REFERENCES episodes(id),
  last_raised_at  TEXT,
  raise_count     INTEGER NOT NULL DEFAULT 0,
  created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
  closed_at       TEXT
) STRICT;

INSERT INTO loops(id, kind, text, item_id, due_at, status, created_at)
SELECT
  id,
  CASE WHEN action LIKE 'Open question:%' THEN 'open_question' ELSE 'reminder' END,
  action,
  COALESCE(item_id, on_item_id),
  due_at,
  CASE status WHEN 'armed' THEN 'open' WHEN 'done' THEN 'done' ELSE 'dropped' END,
  created_at
FROM cues;

DROP VIEW IF EXISTS v_due_cues;
DROP TABLE cues;
CREATE INDEX idx_loops_status_when ON loops(status, remind_at, due_at);
CREATE INDEX idx_loops_item ON loops(item_id, status);
CREATE INDEX idx_loops_counterparty ON loops(counterparty_id, status);

CREATE TRIGGER trg_loops_closed
AFTER UPDATE OF status ON loops
WHEN NEW.status <> 'open' AND OLD.status = 'open'
BEGIN
  UPDATE loops SET closed_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now') WHERE id = NEW.id;
END;

-- 4. Item pages: a change keeps the previous version, and a page knows which episode it is current to.
ALTER TABLE items ADD COLUMN compiled_through INTEGER NOT NULL DEFAULT 0;
UPDATE items SET compiled_through = COALESCE(
  (SELECT CAST(pos AS INTEGER) FROM cursors WHERE name = 'sleep:nrem'),
  (SELECT max(id) FROM episodes),
  0);

CREATE TABLE item_revisions (
  id               INTEGER PRIMARY KEY,
  item_id          TEXT NOT NULL,
  title            TEXT NOT NULL,
  body             TEXT NOT NULL,
  status           TEXT NOT NULL,
  props            TEXT NOT NULL,
  compiled_through INTEGER NOT NULL,
  replaced_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
) STRICT;
CREATE INDEX idx_item_revisions_item ON item_revisions(item_id, id);

-- A changed page saves the old one, bumps updated_at, and (unless the writer set it) counts as current with
-- every episode recorded so far.
CREATE TRIGGER trg_items_revision
AFTER UPDATE OF title, body, status ON items
WHEN OLD.body <> NEW.body OR OLD.title <> NEW.title OR OLD.status <> NEW.status
BEGIN
  INSERT INTO item_revisions(item_id, title, body, status, props, compiled_through)
  VALUES (OLD.id, OLD.title, OLD.body, OLD.status, OLD.props, OLD.compiled_through);
  UPDATE items
  SET updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now'),
      compiled_through = CASE
        WHEN OLD.body <> NEW.body AND NEW.compiled_through = OLD.compiled_through
        THEN COALESCE((SELECT max(id) FROM episodes), 0)
        ELSE NEW.compiled_through
      END
  WHERE id = NEW.id;
END;

-- 5. The always-on agent's own state: the notes it hands to its next wake-up, and what it has told Andrii.
CREATE TABLE agent_notes (
  name       TEXT PRIMARY KEY
    CONSTRAINT "agent note name must not be blank"
    CHECK (length(trim(name)) > 0),
  body       TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
) STRICT;

CREATE TABLE outbox (
  id        INTEGER PRIMARY KEY,
  at        TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
  title     TEXT NOT NULL
    CONSTRAINT "outbox title must not be blank"
    CHECK (length(trim(title)) > 0),
  body      TEXT NOT NULL DEFAULT '',
  loop_id   INTEGER REFERENCES loops(id) ON DELETE SET NULL,
  dedup_key TEXT UNIQUE
) STRICT;
CREATE INDEX idx_outbox_at ON outbox(at);

-- The agent starts from now: what is already in the ledger is not news to it.
INSERT INTO cursors(name, pos) VALUES ('wake:episode', (SELECT CAST(COALESCE(max(id), 0) AS TEXT) FROM episodes));
