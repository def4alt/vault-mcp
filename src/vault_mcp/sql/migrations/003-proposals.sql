-- Proposals: things the always-on agent has prepared and will carry out once Andrii approves.
CREATE TABLE proposals (
  id         INTEGER PRIMARY KEY,
  title      TEXT NOT NULL
    CONSTRAINT "proposal title must not be blank"
    CHECK (length(trim(title)) > 0),
  summary    TEXT NOT NULL DEFAULT '',   -- what it is for and what will happen
  prepared   TEXT NOT NULL DEFAULT '',   -- where the prepared thing is: a draft, a file, a branch, a filled form
  execute    TEXT NOT NULL
    CONSTRAINT "proposal must say exactly what approval sets in motion"
    CHECK (length(trim(execute)) > 0),
  status     TEXT NOT NULL DEFAULT 'proposed'
    CONSTRAINT "proposal status must be proposed, approved, executing, done, failed, or rejected"
    CHECK (status IN ('proposed', 'approved', 'executing', 'done', 'failed', 'rejected')),
  loop_id    INTEGER REFERENCES loops(id) ON DELETE SET NULL,
  episode_id INTEGER REFERENCES episodes(id),
  answer     TEXT NOT NULL DEFAULT '',   -- what Andrii said when deciding, such as a change he wants
  result     TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
  decided_at TEXT,
  closed_at  TEXT
) STRICT;
CREATE INDEX idx_proposals_status ON proposals(status);

CREATE TRIGGER trg_proposals_decided
AFTER UPDATE OF status ON proposals
WHEN OLD.status = 'proposed' AND NEW.status IN ('approved', 'rejected')
BEGIN
  UPDATE proposals SET decided_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now') WHERE id = NEW.id;
END;

CREATE TRIGGER trg_proposals_closed
AFTER UPDATE OF status ON proposals
WHEN NEW.status IN ('done', 'failed', 'rejected') AND OLD.status <> NEW.status
BEGIN
  UPDATE proposals SET closed_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now') WHERE id = NEW.id;
END;
