-- FTS5 full-text search over episodes and items, plus removal of sleep cursors.
-- `episodes.kind` keeps 'sleep' in its CHECK constraint so historical rows remain valid.

CREATE VIRTUAL TABLE episodes_fts USING fts5(
  context, detail, actor, source,
  content='episodes', content_rowid='id',
  tokenize='unicode61 remove_diacritics 2'
);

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

INSERT INTO episodes_fts(episodes_fts) VALUES('rebuild');

CREATE VIRTUAL TABLE items_fts USING fts5(
  id, title, body,
  content='items', content_rowid='rowid',
  tokenize='unicode61 remove_diacritics 2'
);

CREATE TRIGGER trg_items_fts_ai AFTER INSERT ON items BEGIN
  INSERT INTO items_fts(rowid, id, title, body)
  VALUES (new.rowid, new.id, new.title, new.body);
END;

CREATE TRIGGER trg_items_fts_ad AFTER DELETE ON items BEGIN
  INSERT INTO items_fts(items_fts, rowid, id, title, body)
  VALUES ('delete', old.rowid, old.id, old.title, old.body);
END;

CREATE TRIGGER trg_items_fts_au AFTER UPDATE OF id, title, body ON items BEGIN
  INSERT INTO items_fts(items_fts, rowid, id, title, body)
  VALUES ('delete', old.rowid, old.id, old.title, old.body);
  INSERT INTO items_fts(rowid, id, title, body)
  VALUES (new.rowid, new.id, new.title, new.body);
END;

INSERT INTO items_fts(items_fts) VALUES('rebuild');

DELETE FROM cursors WHERE name IN ('sleep:nrem', 'sleep:shy');
