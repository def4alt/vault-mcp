-- The heartbeat's work queue and run record, delivery status on the outbox, and integrity fields on proposals.
--
-- A goal here is one runnable increment: one artifact, checkable acceptance criteria, a verify command and at
-- most a few attempts. Broad goals stay as `items` of kind 'goal' and are referenced through `parent_item`.
-- A run is one attempt at a goal by the heartbeat ticker.

CREATE TABLE goals (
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
  lease_run      TEXT,
  lease_until    TEXT,
  block_reason   TEXT NOT NULL DEFAULT '',
  result         TEXT NOT NULL DEFAULT '',   -- what came out: artifact paths, the proposal, a one-line verdict
  proposal_id    INTEGER REFERENCES proposals(id) ON DELETE SET NULL,
  created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
  updated_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
  closed_at      TEXT,
  CONSTRAINT "a running goal holds a lease and only a running goal does"
    CHECK ((state = 'running') = (lease_run IS NOT NULL AND lease_until IS NOT NULL))
) STRICT;
CREATE INDEX idx_goals_ready ON goals(state, priority DESC, due_at);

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

CREATE TABLE runs (
  id             TEXT PRIMARY KEY,           -- hbr_<yyyymmddTHHMM>_<n>
  goal_id        TEXT NOT NULL REFERENCES goals(id) ON UPDATE CASCADE,
  attempt        INTEGER NOT NULL CHECK (attempt >= 1),
  trigger        TEXT NOT NULL,              -- tick:<iso> | manual
  session_id     TEXT,
  worktree_dir   TEXT,
  branch         TEXT,
  pr_url         TEXT,
  state          TEXT NOT NULL DEFAULT 'claimed'
    CONSTRAINT "run state must be claimed, running, verifying, succeeded, failed, blocked, or killed"
    CHECK (state IN ('claimed', 'running', 'verifying', 'succeeded', 'failed', 'blocked', 'killed')),
  started_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
  ended_at       TEXT,
  exit_reason    TEXT NOT NULL DEFAULT '',
  artifacts      TEXT NOT NULL DEFAULT '[]'
    CONSTRAINT "run artifacts must be a JSON array"
    CHECK (json_valid(artifacts) AND json_type(artifacts) = 'array'),
  verification   TEXT CHECK (verification IS NULL OR json_valid(verification)),
  critic         TEXT CHECK (critic IS NULL OR json_valid(critic)),
  steps          INTEGER NOT NULL DEFAULT 0,
  tokens_fresh   INTEGER NOT NULL DEFAULT 0,
  cache_read     INTEGER NOT NULL DEFAULT 0,
  plan_before    TEXT CHECK (plan_before IS NULL OR json_valid(plan_before)),
  plan_after     TEXT CHECK (plan_after IS NULL OR json_valid(plan_after)),
  audit_episode  INTEGER REFERENCES episodes(id),
  UNIQUE (goal_id, attempt)
) STRICT;
CREATE INDEX idx_runs_started ON runs(started_at);

CREATE TRIGGER trg_runs_ended
AFTER UPDATE OF state ON runs
WHEN NEW.state IN ('succeeded', 'failed', 'blocked', 'killed') AND OLD.state <> NEW.state
BEGIN
  UPDATE runs SET ended_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now') WHERE id = NEW.id;
END;

-- Delivery status: a row records an attempt, not a success.
ALTER TABLE outbox ADD COLUMN status TEXT NOT NULL DEFAULT 'sent'
  CONSTRAINT "outbox status must be sent, failed, or skipped"
  CHECK (status IN ('sent', 'failed', 'skipped'));
ALTER TABLE outbox ADD COLUMN attempts INTEGER NOT NULL DEFAULT 1;

-- An approval binds to the exact payload, is single-use and expires.
ALTER TABLE proposals ADD COLUMN action_class TEXT
  CONSTRAINT "proposal action_class must be send, pay, deploy, delete, account, legal, or other"
  CHECK (action_class IS NULL OR action_class IN ('send', 'pay', 'deploy', 'delete', 'account', 'legal', 'other'));
ALTER TABLE proposals ADD COLUMN payload_hash TEXT;
ALTER TABLE proposals ADD COLUMN expires_at TEXT;
ALTER TABLE proposals ADD COLUMN goal_id TEXT REFERENCES goals(id) ON DELETE SET NULL;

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
