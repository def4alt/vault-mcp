-- The heartbeat at a glance: open goals and those closed in the last 7 days, with the ticker's mode and the
-- latest audit episode for each. The attempt's transcript and token use are in its OpenCode session.

DROP VIEW IF EXISTS v_heartbeat;

CREATE VIEW v_heartbeat AS
SELECT
  g.id,
  g.title,
  g.state,
  g.autonomy,
  g.priority,
  g.attempts,
  g.max_attempts,
  g.session_id,
  g.lease_until,
  g.not_before,
  g.due_at,
  g.block_reason,
  g.result,
  g.proposal_id,
  g.updated_at,
  json_extract(c.props, '$.mode') AS mode,
  (SELECT e.id FROM episodes e
    WHERE e.actor = 'heartbeat' AND e.context = 'goal:' || g.id
    ORDER BY e.id DESC LIMIT 1) AS last_episode
FROM goals g
LEFT JOIN items c ON c.id = 'heartbeat-config'
WHERE g.state NOT IN ('done', 'dropped', 'killed')
   OR g.closed_at >= strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-7 days')
ORDER BY (g.state = 'running') DESC, (g.state IN ('review', 'blocked')) DESC, g.priority DESC, g.created_at;
