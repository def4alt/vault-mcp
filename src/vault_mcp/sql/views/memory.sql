-- Deterministic views over the ledger: activity, open loops, what the always-on agent has not seen, and
-- co-occurrence for the nightly sleep.

DROP VIEW IF EXISTS v_cooccurrence_window;
DROP VIEW IF EXISTS v_cooccurrence;
DROP VIEW IF EXISTS v_unconsolidated_episodes;
DROP VIEW IF EXISTS v_active_items;
DROP VIEW IF EXISTS v_open_loops;
DROP VIEW IF EXISTS v_unfolded;
DROP VIEW IF EXISTS v_wake_episodes;
DROP VIEW IF EXISTS v_wake_loops;

CREATE VIEW v_active_items AS
SELECT
  i.id,
  i.kind,
  i.title,
  i.body,
  i.props,
  i.updated_at,
  COUNT(e.id) AS episode_count,
  MAX(e.at) AS last_at,
  CASE
    WHEN COUNT(e.id) = 0 THEN 0.0
    ELSE round(ln(SUM(pow(max(0.05, julianday('now') - julianday(e.at)), -0.5))), 4)
  END AS base_level
FROM items i
LEFT JOIN episode_items ei ON ei.item_id = i.id
LEFT JOIN episodes e ON e.id = ei.episode_id AND e.kind <> 'sleep'
WHERE i.status = 'active'
GROUP BY i.id, i.kind, i.title, i.body, i.props, i.updated_at;

CREATE VIEW v_unconsolidated_episodes AS
SELECT
  e.id,
  e.at,
  e.kind,
  e.source,
  e.context,
  e.detail,
  e.confidence,
  e.uri
FROM episodes e
WHERE e.kind <> 'sleep'
  AND e.id > COALESCE((SELECT CAST(pos AS INTEGER) FROM cursors WHERE name = 'sleep:nrem'), 0)
ORDER BY e.id ASC;

CREATE VIEW v_cooccurrence AS
SELECT
  a.item_id AS item_a,
  b.item_id AS item_b,
  COUNT(*) AS co_count,
  MAX(e.at) AS last_at
FROM episode_items a
JOIN episode_items b
  ON a.episode_id = b.episode_id
 AND a.item_id < b.item_id
JOIN episodes e
  ON e.id = a.episode_id
 AND e.kind <> 'sleep'
GROUP BY a.item_id, b.item_id
ORDER BY co_count DESC, last_at DESC;

CREATE VIEW v_cooccurrence_window AS
SELECT
  a.item_id AS item_a,
  b.item_id AS item_b,
  COUNT(*) AS co_count,
  MAX(e.at) AS last_at
FROM episodes e
JOIN episode_items a ON a.episode_id = e.id
JOIN episode_items b
  ON b.episode_id = e.id
 AND a.item_id < b.item_id
WHERE e.id > COALESCE((SELECT CAST(pos AS INTEGER) FROM cursors WHERE name = 'sleep:shy'), 0)
  AND e.kind <> 'sleep'
GROUP BY a.item_id, b.item_id
ORDER BY co_count DESC, last_at DESC;

-- Open loops, soonest first, with who each is with and whether it is overdue.
CREATE VIEW v_open_loops AS
SELECT
  l.id,
  l.kind,
  l.text,
  l.item_id,
  i.title AS item_title,
  l.counterparty_id,
  p.title AS counterparty,
  l.due_at,
  l.remind_at,
  l.episode_id,
  l.last_raised_at,
  l.raise_count,
  l.created_at,
  CASE WHEN l.due_at IS NOT NULL AND l.due_at < strftime('%Y-%m-%dT%H:%M:%SZ', 'now') THEN 1 ELSE 0 END AS overdue
FROM loops l
LEFT JOIN items i ON i.id = l.item_id
LEFT JOIN items p ON p.id = l.counterparty_id
WHERE l.status = 'open'
ORDER BY COALESCE(l.remind_at, l.due_at) IS NULL, COALESCE(l.remind_at, l.due_at) ASC, l.id ASC;

-- Items whose page is older than what has been recorded about them.
CREATE VIEW v_unfolded AS
SELECT
  i.id AS item_id,
  i.kind,
  i.title,
  i.compiled_through,
  COUNT(e.id) AS newer_episodes,
  MAX(e.at) AS newest_at
FROM items i
JOIN episode_items ei ON ei.item_id = i.id
JOIN episodes e ON e.id = ei.episode_id AND e.id > i.compiled_through AND e.kind <> 'sleep'
WHERE i.status = 'active'
GROUP BY i.id, i.kind, i.title, i.compiled_through
ORDER BY newer_episodes DESC, newest_at DESC;

-- What the always-on agent has not seen yet: episodes other writers recorded since its cursor.
CREATE VIEW v_wake_episodes AS
SELECT e.id, e.at, e.kind, e.source, e.actor, e.trust, e.context, e.detail, e.uri,
  (SELECT group_concat(item_id, ',') FROM episode_items WHERE episode_id = e.id) AS items
FROM episodes e
WHERE e.id > COALESCE((SELECT CAST(pos AS INTEGER) FROM cursors WHERE name = 'wake:episode'), 0)
  AND e.kind <> 'sleep'
  AND e.source <> 'collaborator'
ORDER BY e.id ASC;

-- Loops to raise now: due or to be reminded of, and not raised in the last 20 hours.
CREATE VIEW v_wake_loops AS
SELECT *
FROM v_open_loops
WHERE COALESCE(remind_at, due_at) <= strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
  AND (last_raised_at IS NULL OR last_raised_at < strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-20 hours'));
