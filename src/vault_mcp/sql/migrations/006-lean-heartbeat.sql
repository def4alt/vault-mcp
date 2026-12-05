-- Keep only state no other system holds.
--
-- A heartbeat attempt is an OpenCode session (transcript, tokens, outcome and timestamps live there, the session
-- metadata names the goal and attempt, Atuin captures the thread) plus one audit episode in the ledger, so the
-- `runs` table goes. A goal keeps the session of its current or last attempt in `session_id`.
-- Outbox delivery status and the proposal columns nothing filled or enforced go too; the 72-hour expiry stays.

DROP TABLE runs;

-- proposals without action_class, payload_hash and goal_id (goals.proposal_id is the one link).
ALTER TABLE proposals RENAME TO proposals_old;  -- goals now points at proposals_old
CREATE TABLE proposals (
  id         INTEGER PRIMARY KEY,
  title      TEXT NOT NULL
    CONSTRAINT "proposal title must not be blank"
    CHECK (length(trim(title)) > 0),
  summary    TEXT NOT NULL DEFAULT '',
  prepared   TEXT NOT NULL DEFAULT '',
  execute    TEXT NOT NULL
    CONSTRAINT "proposal must say exactly what approval sets in motion"
    CHECK (length(trim(execute)) > 0),
  status     TEXT NOT NULL DEFAULT 'proposed'
    CONSTRAINT "proposal status must be proposed, approved, executing, done, failed, or rejected"
    CHECK (status IN ('proposed', 'approved', 'executing', 'done', 'failed', 'rejected')),
  loop_id    INTEGER REFERENCES loops(id) ON DELETE SET NULL,
  episode_id INTEGER REFERENCES episodes(id),
  answer     TEXT NOT NULL DEFAULT '',
  result     TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
  expires_at TEXT,
  decided_at TEXT,
  closed_at  TEXT
) STRICT;
INSERT INTO proposals(id, title, summary, prepared, execute, status, loop_id, episode_id, answer, result,
                          created_at, expires_at, decided_at, closed_at)
SELECT id, title, summary, prepared, execute, status, loop_id, episode_id, answer, result,
       created_at, expires_at, decided_at, closed_at
FROM proposals_old;

-- goals: lease_run becomes session_id, which outlives the lease (the last attempt's session).
CREATE TABLE goals_new (
  id             TEXT PRIMARY KEY
    CONSTRAINT "goal id must be a slug"
    CHECK (id GLOB '[a-z0-9]*' AND id NOT GLOB '*[^a-z0-9-]*'),
  parent_item    TEXT REFERENCES items(id) ON UPDATE CASCADE ON DELETE SET NULL,
  title          TEXT NOT NULL
    CONSTRAINT "goal title must not be blank"
    CHECK (length(trim(title)) > 0),
  objective      TEXT NOT NULL
    CONSTRAINT "goal objective must not be blank"
    CHECK (length(trim(objective)) > 0),
  acceptance     TEXT NOT NULL
    CONSTRAINT "goal acceptance must be a non-empty JSON array of checkable criteria"
    CHECK (json_valid(acceptance) AND json_type(acceptance) = 'array' AND json_array_length(acceptance) > 0),
  verify_cmd     TEXT NOT NULL
    CONSTRAINT "goal must have a verify command"
    CHECK (length(trim(verify_cmd)) > 0),
  autonomy       TEXT NOT NULL DEFAULT 'explore'
    CONSTRAINT "goal autonomy must be read, explore, prepare, or build"
    CHECK (autonomy IN ('read', 'explore', 'prepare', 'build')),
  allowed_paths  TEXT NOT NULL DEFAULT '[]'
    CONSTRAINT "goal allowed_paths must be a JSON array"
    CHECK (json_valid(allowed_paths) AND json_type(allowed_paths) = 'array'),
  worktree       TEXT
    CONSTRAINT "goal worktree must be JSON {project, branch}"
    CHECK (worktree IS NULL OR json_valid(worktree)),
  state          TEXT NOT NULL DEFAULT 'backlog'
    CONSTRAINT "goal state must be backlog, ready, running, review, blocked, done, dropped, or killed"
    CHECK (state IN ('backlog', 'ready', 'running', 'review', 'blocked', 'done', 'dropped', 'killed')),
  priority       INTEGER NOT NULL DEFAULT 50
    CONSTRAINT "goal priority must be 0 to 100"
    CHECK (priority BETWEEN 0 AND 100),
  origin         TEXT NOT NULL
    CONSTRAINT "goal origin must be andrii, collaborator, loop, or event"
    CHECK (origin IN ('andrii', 'collaborator', 'loop', 'event')),
  source_episode INTEGER REFERENCES episodes(id),
  source_loop    INTEGER REFERENCES loops(id) ON DELETE SET NULL,
  dedup_key      TEXT NOT NULL UNIQUE,
  not_before     TEXT,
  due_at         TEXT,
  attempts       INTEGER NOT NULL DEFAULT 0,
  max_attempts   INTEGER NOT NULL DEFAULT 2
    CONSTRAINT "goal max_attempts must be 1 to 5"
    CHECK (max_attempts BETWEEN 1 AND 5),
  session_id     TEXT,                       -- OpenCode session of the current or last attempt
  lease_until    TEXT,
  block_reason   TEXT NOT NULL DEFAULT '',
  result         TEXT NOT NULL DEFAULT '',
  proposal_id    INTEGER REFERENCES proposals(id) ON DELETE SET NULL,
  created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
  updated_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
  closed_at      TEXT,
  CONSTRAINT "a running goal holds a lease and a session, and only a running goal holds a lease"
    CHECK ((state = 'running') = (lease_until IS NOT NULL) AND (state <> 'running' OR session_id IS NOT NULL))
) STRICT;
INSERT INTO goals_new(id, parent_item, title, objective, acceptance, verify_cmd, autonomy, allowed_paths, worktree,
                      state, priority, origin, source_episode, source_loop, dedup_key, not_before, due_at, attempts,
                      max_attempts, session_id, lease_until, block_reason, result, proposal_id, created_at,
                      updated_at, closed_at)
SELECT id, parent_item, title, objective, acceptance, verify_cmd, autonomy, allowed_paths, worktree,
       state, priority, origin, source_episode, source_loop, dedup_key, not_before, due_at, attempts,
       max_attempts, lease_run, lease_until, block_reason, result, proposal_id, created_at, updated_at, closed_at
FROM goals;

DROP TABLE goals;
DROP TABLE proposals_old;
ALTER TABLE goals_new RENAME TO goals;

CREATE INDEX idx_proposals_status ON proposals(status);
CREATE INDEX idx_goals_ready ON goals(state, priority DESC, due_at);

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

CREATE TRIGGER trg_proposals_expiry
AFTER INSERT ON proposals
WHEN NEW.expires_at IS NULL
BEGIN
  UPDATE proposals SET expires_at = strftime('%Y-%m-%dT%H:%M:%SZ', NEW.created_at, '+72 hours') WHERE id = NEW.id;
END;

CREATE TRIGGER trg_proposals_no_stale_approval
BEFORE UPDATE OF status ON proposals
WHEN OLD.status = 'proposed' AND NEW.status = 'approved'
  AND OLD.expires_at IS NOT NULL AND OLD.expires_at < strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
BEGIN
  SELECT RAISE(ABORT, 'proposal expired: prepare it again and propose anew');
END;

CREATE TRIGGER trg_goals_touch
AFTER UPDATE ON goals
WHEN NEW.updated_at = OLD.updated_at
BEGIN
  UPDATE goals SET updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now') WHERE id = NEW.id;
END;

CREATE TRIGGER trg_goals_closed
AFTER UPDATE OF state ON goals
WHEN NEW.state IN ('done', 'dropped', 'killed') AND OLD.state <> NEW.state
BEGIN
  UPDATE goals SET closed_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now') WHERE id = NEW.id;
END;

ALTER TABLE outbox DROP COLUMN status;
ALTER TABLE outbox DROP COLUMN attempts;

-- The ingest moved to Atuin threads for sessions and to CalDAV for the calendar.
DELETE FROM cursors WHERE name = 'ingest:browse:calendar';
UPDATE cursors SET name = 'ingest:threads' WHERE name = 'ingest:opencode';
DELETE FROM agent_notes WHERE name = 'heartbeat';
