"""Migration 008 drops the trust machinery from a v7 ledger without losing what was said."""
from __future__ import annotations

import contextlib
import shutil
from pathlib import Path

import pytest

from vault_mcp import store


def test_migration_008_drops_trust_and_keeps_the_ledger(tmp_path: Path) -> None:
    db_path = tmp_path / "v7.db"
    mdir = tmp_path / "m7"
    mdir.mkdir()
    for path in sorted(store.MIGRATIONS_DIR.glob("00[1-7]-*.sql")):
        shutil.copy(path, mdir)
    with contextlib.closing(store.connect(db_path)) as conn:
        assert store.apply_migrations(conn, migrations_dir=mdir) == 7
        conn.execute("INSERT INTO items(id, kind, title, body) VALUES ('flat', 'concept', 'Flat', 'Rent 780 EUR.')")
        cur = conn.execute(
            "INSERT INTO episodes(at, kind, source, actor, address, auth, context, detail, confidence, trust) VALUES "
            "('2026-12-01T00:00:00Z', 'note', 'email', 'Landlord', 'landlord@example.org', 'dmarc=pass', 'rent', "
            "'Rent is 780 EUR.', 'high', 'known')"
        )
        episode_id = int(cur.lastrowid)
        conn.execute("INSERT INTO episode_items(episode_id, item_id, role) VALUES (?, 'flat', 'about')", (episode_id,))
        conn.execute("INSERT INTO identities(address, item_id, trust) VALUES ('landlord@example.org', 'flat', 'known')")
        assert store.apply_migrations(conn) == 8

    with contextlib.closing(store.connect(db_path)) as conn:
        row = dict(conn.execute("SELECT * FROM episodes").fetchone())
        assert row == {
            "id": episode_id, "at": "2026-12-01T00:00:00Z", "kind": "note", "source": "email", "context": "rent",
            "detail": "Rent is 780 EUR.", "uri": None, "actor": "Landlord", "address": "landlord@example.org",
        }
        assert conn.execute("SELECT count(*) FROM episode_items").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM episodes_fts WHERE episodes_fts MATCH 'Rent'").fetchone()[0] == 1
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'identities'").fetchone() is None
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        with pytest.raises(Exception, match="append-only"):
            conn.execute("UPDATE episodes SET detail = 'Rent is 700 EUR.' WHERE id = ?", (episode_id,))
        with pytest.raises(Exception, match="append-only"):
            conn.execute("DELETE FROM episodes WHERE id = ?", (episode_id,))
