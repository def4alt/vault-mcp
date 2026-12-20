"""Tests for vault-mcp: two-DB split, migrations, int8 vectors, views, path jail, recall, and auth."""
from __future__ import annotations

import contextlib
import datetime as dt
import shutil
import socket
import sqlite3
import threading
import time
from pathlib import Path

import httpx2
import pytest
import uvicorn
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError

from vault_mcp import config, documents, embed, files, signing, store, uploads
from vault_mcp.app.auth import ApiKeys, Gatekeeper, build_auth
from vault_mcp.app.server import build


def _iso_days_ago(days: float) -> str:
    ts = dt.datetime.now(dt.UTC) - dt.timedelta(days=days)
    return ts.strftime("%Y-%m-%dT%H:%M:%SZ")


def _insert_item(conn, item_id: str, kind: str = "concept", title: str | None = None, body: str = "") -> None:
    conn.execute(
        "INSERT INTO items(id, kind, title, body) VALUES (?, ?, ?, ?)",
        (item_id, kind, title or item_id.replace("-", " ").title(), body),
    )


def _insert_episode(
    conn,
    kind: str,
    at: str,
    bindings: list[tuple[str, str]],
    *,
    source: str = "assistant",
    context: str = "",
    detail: str = "",
) -> int:
    cur = conn.execute(
        "INSERT INTO episodes(at, kind, source, context, detail) VALUES (?, ?, ?, ?, ?)",
        (at, kind, source, context, detail),
    )
    ep_id = int(cur.lastrowid)
    for item_id, role in bindings:
        conn.execute(
            "INSERT INTO episode_items(episode_id, item_id, role) VALUES (?, ?, ?)",
            (ep_id, item_id, role),
        )
    return ep_id


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "vault"
    root.mkdir()
    db_path = tmp_path / "db" / "vault.db"
    vec_path = tmp_path / "db" / "vectors.db"
    views_dir = root / "usr" / "views"
    views_dir.mkdir(parents=True)
    settings = {
        "VAULT_ROOT": root,
        "DOCS_ROOT": tmp_path / "documents",
        "LINK_SECRET": "test-link-secret",
        "CACHE_ROOT": tmp_path / "cache",
        "DB_PATH": db_path,
        "VEC_DB_PATH": None,
        "VIEWS_DIR": views_dir,
        "EMBED_MODEL": "",
        "PUBLIC_URL": "https://vault.example",
        "GITHUB_CLIENT_ID": "",
        "GITHUB_CLIENT_SECRET": "",
        "JWT_SIGNING_KEY": "",
        "ALLOWED_GITHUB_LOGINS": {"def4alt"},
        "API_KEYS": {},
    }
    for name, value in settings.items():
        monkeypatch.setattr(config, name, value)
    store.init_db(db_path, views_dir=views_dir, vec_db_path=vec_path)
    return root, db_path, vec_path


@pytest.fixture
def server(env, monkeypatch: pytest.MonkeyPatch):
    _, _, _ = env
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    monkeypatch.setattr(config, "PUBLIC_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setattr(config, "API_KEYS", {"opencode": "opencode-key"})
    app = uvicorn.Server(uvicorn.Config(build().http_app(path="/mcp"), port=port, log_level="error"))
    thread = threading.Thread(target=app.run, daemon=True)
    thread.start()
    while not app.started:
        time.sleep(0.05)
    yield config.PUBLIC_URL
    app.should_exit = True
    thread.join()


async def call(tool: str, **args) -> dict:
    async with Client(build()) as c:
        res = await c.call_tool(tool, args)
        return res.structured_content if res.structured_content is not None else res.data


def test_two_db_split_and_migrations_versioning(env, tmp_path: Path) -> None:
    _, db_path, vec_path = env
    with contextlib.closing(store.connect(db_path)) as conn:
        tables = {
            r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        expected_main = {"items", "links", "loops", "episodes", "episode_items", "cursors",
                         "item_revisions", "agent_notes", "outbox", "proposals", "episodes_fts", "items_fts",
                         "goals"}
        assert expected_main <= tables
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 8
        triggers = conn.execute("SELECT name, tbl_name FROM sqlite_master WHERE type = 'trigger'").fetchall()
        assert {r["name"] for r in triggers} == {
            "trg_links_requires_no_cycle_ins",
            "trg_links_requires_no_cycle_upd",
            "trg_episodes_append_only_del",
            "trg_episodes_append_only_upd",
            "trg_loops_closed",
            "trg_items_revision",
            "trg_proposals_decided",
            "trg_proposals_closed",
            "trg_episodes_fts_ai",
            "trg_episodes_fts_ad",
            "trg_items_fts_ai",
            "trg_items_fts_ad",
            "trg_items_fts_au",
            "trg_goals_touch",
            "trg_goals_closed",
            "trg_proposals_expiry",
            "trg_proposals_no_stale_approval",
        }

    with contextlib.closing(store.connect(vec_path)) as vconn:
        vec_tables = {
            r["name"] for r in vconn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        assert {"items_vec", "episodes_vec", "documents", "doc_chunks", "doc_chunks_fts"} <= vec_tables

    mdir = tmp_path / "migrations"
    shutil.copytree(store.MIGRATIONS_DIR, mdir)
    (mdir / "009-extra.sql").write_text("CREATE INDEX IF NOT EXISTS idx_items_updated ON items(updated_at);")
    with contextlib.closing(store.connect(db_path)) as conn:
        ver = store.apply_migrations(conn, migrations_dir=mdir)
        assert ver == 9
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 9
        assert store.apply_migrations(conn, migrations_dir=mdir) == 9
        idx = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND name = 'idx_items_updated'"
        ).fetchone()
        assert idx is not None


def test_goals_lease_heartbeat_view_and_proposal_expiry(env) -> None:
    _, db_path, _ = env
    with contextlib.closing(store.connect(db_path)) as conn:
        add = ("INSERT INTO goals(id, title, objective, acceptance, verify_cmd, origin, dedup_key) "
               "VALUES (?, 'Agenda', 'Draft the agenda', ?, 'test -s agenda.md', 'andrii', ?)")
        conn.execute(add, ("thesis-agenda", '["lists three questions"]', "k1"))
        for bad in [("Bad Id", '["x"]', "k2"), ("empty-acceptance", "[]", "k3"), ("dup", '["x"]', "k1")]:
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(add, bad)
        for bad in ["state = 'running'", "state = 'running', lease_until = '2099-01-01T00:00:00Z'"]:
            with pytest.raises(sqlite3.IntegrityError, match="lease"):
                conn.execute(f"UPDATE goals SET {bad} WHERE id = 'thesis-agenda'")
        conn.execute("UPDATE goals SET state = 'running', lease_until = '2099-01-01T00:00:00Z', "
                     "session_id = 'ses_hb_1' WHERE id = 'thesis-agenda'")
        assert [tuple(r) for r in conn.execute("SELECT id, state FROM v_heartbeat")] == [("thesis-agenda", "running")]
        conn.execute("UPDATE goals SET state = 'done', lease_until = NULL WHERE id = 'thesis-agenda'")
        row = conn.execute("SELECT session_id, closed_at IS NOT NULL FROM goals").fetchone()
        assert tuple(row) == ("ses_hb_1", 1)

        conn.execute("INSERT INTO proposals(title, execute, created_at) VALUES ('Old', 'x', '2020-01-01T00:00:00Z')")
        conn.execute("INSERT INTO proposals(title, execute) VALUES ('Fresh', 'y')")
        assert conn.execute("SELECT expires_at FROM proposals WHERE id = 1").fetchone()[0] == "2020-01-04T00:00:00Z"
        with pytest.raises(sqlite3.IntegrityError, match="expired"):
            conn.execute("UPDATE proposals SET status = 'approved' WHERE id = 1")
        conn.execute("UPDATE proposals SET status = 'approved' WHERE id = 2")


def test_requires_dag_trigger_blocks_cycles(env) -> None:
    _, db_path, _ = env
    with contextlib.closing(store.connect(db_path)) as conn:
        for item_id in ("a", "b", "c"):
            _insert_item(conn, item_id)
        conn.execute("INSERT INTO links(src, rel, dst) VALUES ('a', 'requires', 'b')")
        conn.execute("INSERT INTO links(src, rel, dst) VALUES ('b', 'requires', 'c')")

        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO links(src, rel, dst) VALUES ('c', 'requires', 'a')")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO links(src, rel, dst) VALUES ('a', 'relates', 'a')")

        conn.execute("UPDATE links SET weight = 0.75 WHERE src = 'a' AND rel = 'requires' AND dst = 'b'")
        conn.execute("INSERT INTO links(src, rel, dst, status) VALUES ('c', 'requires', 'a', 'rejected')")

        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE links SET status = 'active' WHERE src = 'c' AND rel = 'requires' AND dst = 'a'")

        conn.execute("INSERT INTO links(src, rel, dst) VALUES ('b', 'relates', 'a')")


def test_tutor_views_and_memory_views_with_cooccurrence_window(env) -> None:
    _, db_path, _ = env
    with contextlib.closing(store.connect(db_path)) as conn:
        for cid in (
            "c_unseen",
            "c_exposed",
            "c_learning",
            "c_acquired",
            "c_robust",
            "c_transferred",
            "c_contested",
            "c_due",
            "c_next",
            "c_blocked",
        ):
            _insert_item(conn, cid)
        _insert_item(conn, "mis-norm", kind="misconception", title="Raw Pixel DLT")
        _insert_item(conn, "homography")
        _insert_item(conn, "alex", kind="person", title="Alex")

        _insert_episode(conn, "exposure", _iso_days_ago(2.0), [("c_exposed", "about")])
        _insert_episode(conn, "partial", _iso_days_ago(0.2), [("c_learning", "tested")])
        _insert_episode(conn, "recall", _iso_days_ago(0.1), [("c_acquired", "tested")])
        _insert_episode(conn, "exposure", _iso_days_ago(4.0), [("c_robust", "about")])
        _insert_episode(conn, "recall", _iso_days_ago(3.0), [("c_robust", "tested")])
        _insert_episode(conn, "recall", _iso_days_ago(1.5), [("c_robust", "tested")])
        _insert_episode(conn, "recall", _iso_days_ago(4.0), [("c_transferred", "tested")])
        _insert_episode(conn, "recall", _iso_days_ago(2.5), [("c_transferred", "tested")])
        _insert_episode(conn, "transfer", _iso_days_ago(0.5), [("c_transferred", "tested")])
        _insert_episode(conn, "recall", _iso_days_ago(0.2), [("c_contested", "tested")])
        conn.execute("INSERT INTO links(src, rel, dst) VALUES ('mis-norm', 'contradicts', 'c_contested')")
        _insert_episode(conn, "recall", _iso_days_ago(10.0), [("c_due", "tested")])
        conn.execute("INSERT INTO links(src, rel, dst) VALUES ('c_acquired', 'requires', 'c_next')")
        conn.execute("INSERT INTO links(src, rel, dst) VALUES ('c_learning', 'requires', 'c_blocked')")

        standings = {
            r["item_id"]: dict(r)
            for r in conn.execute("SELECT * FROM v_concept_state").fetchall()
        }
        assert standings["c_unseen"]["standing"] == "unseen"
        assert standings["c_exposed"]["standing"] == "exposed"
        assert standings["c_learning"]["standing"] == "learning"
        assert standings["c_acquired"]["standing"] == "acquired"
        assert standings["c_robust"]["standing"] == "robust"
        assert standings["c_transferred"]["standing"] == "transferred"
        assert standings["c_contested"]["standing"] == "contested"
        assert standings["c_due"]["is_due"] == 1

        queue_ids = [r["item_id"] for r in conn.execute("SELECT item_id FROM v_review_queue").fetchall()]
        assert queue_ids[0] == "c_contested"
        assert "c_due" in queue_ids
        next_ids = {r["item_id"] for r in conn.execute("SELECT item_id FROM v_study_next").fetchall()}
        assert "c_next" in next_ids
        assert "c_blocked" not in next_ids

        conn.execute(
            "INSERT INTO loops(item_id, due_at, text) VALUES ('alex', ?, 'Sync now')",
            (_iso_days_ago(0.1),),
        )
        conn.execute(
            "INSERT INTO loops(item_id, due_at, text) VALUES ('alex', ?, 'Future loop')",
            (_iso_days_ago(-3.0),),
        )
        _insert_episode(conn, "note", _iso_days_ago(0.2), [("alex", "person"), ("homography", "about")])
        _insert_episode(conn, "miss", _iso_days_ago(0.1), [("alex", "person"), ("homography", "tested")])
        _insert_episode(conn, "sleep", _iso_days_ago(0.05), [("homography", "about")], source="sleep")

        due = [r["text"] for r in conn.execute("SELECT text FROM v_wake_loops").fetchall()]
        assert due == ["Sync now"]
        assert [r["text"] for r in conn.execute("SELECT text FROM v_open_loops")] == ["Sync now", "Future loop"]
        views = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'view'").fetchall()}
        assert "v_unconsolidated_episodes" not in views
        assert "v_cooccurrence_window" not in views
        co = conn.execute("SELECT item_a, item_b, co_count FROM v_cooccurrence").fetchone()
        assert (co["item_a"], co["item_b"], co["co_count"]) == ("alex", "homography", 2)
        active = {r["id"]: r for r in conn.execute("SELECT * FROM v_active_items").fetchall()}
        assert active["homography"]["episode_count"] > 0
        assert active["homography"]["base_level"] is not None


async def test_path_jail_and_live_view_reload(env) -> None:
    root, _, _ = env
    pdf_bytes = b"%PDF-1.4\nfake-raw-pdf-bytes"
    first = uploads.store_bytes(pdf_bytes, "scan.pdf")
    second = uploads.store_bytes(pdf_bytes, "SCAN.PDF")
    assert not first["duplicate"] and second["duplicate"]
    assert first["path"] == second["path"]

    meta = files.read_file(root, str(first["path"]))
    assert meta["binary"] is True

    files.write_file(root, "notes/homography.md", "A" * 20)
    page = files.read_file(root, "notes/homography.md", offset=0, limit=8)
    assert page["truncated"] is True and page["text"] == "AAAAAAAA" and page["next_offset"] == 8

    for bad in ("../outside.txt", "backups/vault.db", "blobs/overwrite.bin"):
        with pytest.raises(ValueError):
            files.write_file(root, bad, "bad")

    view_sql = (
        "DROP VIEW IF EXISTS v_custom_people;\n"
        "CREATE VIEW v_custom_people AS SELECT id FROM items WHERE kind = 'person';"
    )
    res = await call("file", action="write", path="usr/views/custom.sql", content=view_sql)
    assert res["path"] == "usr/views/custom.sql"
    res_q = await call("sql", query="SELECT id FROM v_custom_people")
    assert res_q["rows"] == []

    del_res = await call("file", action="delete", path="usr/views/custom.sql")
    assert del_res["deleted"] is True


def test_sql_authorizer_int8_vectors_returning_and_rebuild(env, monkeypatch: pytest.MonkeyPatch) -> None:
    _, db_path, vec_path = env
    for bad_sql in (
        "ATTACH ':memory:' AS other",
        f"VACUUM INTO '{db_path.parent / 'steal.db'}'",
        "DROP TABLE items",
    ):
        with pytest.raises(ValueError):
            store.run_sql(db_path, bad_sql, vec_db_path=vec_path)

    for i in range(120):
        store.run_sql(
            db_path,
            "INSERT INTO items(id, kind, title, body) VALUES (?, 'concept', ?, ?)",
            [f"item-{i:03d}", f"Concept {i}", f"Notes about topic {i} and projective matrix"],
            vec_db_path=vec_path,
        )

    ret = store.run_sql(
        db_path,
        "INSERT INTO items(id, kind, title, body) "
        "VALUES ('ret-item', 'concept', 'Returned', 'Quaternion rotation') RETURNING id",
        vec_db_path=vec_path,
    )
    assert ret["rows"] == [{"id": "ret-item"}]
    with contextlib.closing(store.connect(vec_path)) as vconn:
        assert vconn.execute("SELECT 1 FROM items_vec WHERE item_id = 'ret-item'").fetchone() is not None

    bad_vec_insert = (
        "INSERT INTO vec.items_vec(item_id, model, content_hash, embedding) "
        "VALUES ('bad', 'x', zeroblob(16), zeroblob(260))"
    )
    with pytest.raises(ValueError):
        store.run_sql(db_path, bad_vec_insert, vec_db_path=vec_path)
    with pytest.raises(ValueError):
        store.run_sql(db_path, "DELETE FROM vec.items_vec WHERE item_id = 'item-000'", vec_db_path=vec_path)

    p1 = store.run_sql(db_path, "SELECT id FROM items ORDER BY id", limit=100, vec_db_path=vec_path)
    assert len(p1["rows"]) == 100 and p1["truncated"] is True
    p2 = store.run_sql(
        db_path, "SELECT id FROM items ORDER BY id", limit=100, cursor=p1["next_cursor"], vec_db_path=vec_path
    )
    assert len(p2["rows"]) == 21 and p2["truncated"] is False

    vec_query = (
        "SELECT item_id, cosine(embedding, embed('projective matrix')) AS sim "
        "FROM vec.items_vec ORDER BY sim DESC LIMIT 3"
    )
    vec_res = store.run_sql(db_path, vec_query, vec_db_path=vec_path)
    assert len(vec_res["rows"]) == 3 and vec_res["rows"][0]["sim"] > 0.0

    with contextlib.closing(store.connect(vec_path)) as vconn:
        row0 = vconn.execute("SELECT content_hash, embedding FROM items_vec WHERE item_id = 'item-000'").fetchone()
        assert len(row0["content_hash"]) == 16
        assert len(row0["embedding"]) == embed.INT8_HEADER.size + embed.HASH_DIM
        before_blob = bytes(row0["embedding"])

    store.run_sql(
        db_path,
        "UPDATE items SET body = 'Completely rewritten orbital mechanics note' WHERE id = 'item-000'",
        vec_db_path=vec_path,
    )
    store.run_sql(db_path, "DELETE FROM items WHERE id = 'item-001'", vec_db_path=vec_path)

    with contextlib.closing(store.connect(vec_path)) as vconn:
        after_blob = bytes(vconn.execute("SELECT embedding FROM items_vec WHERE item_id = 'item-000'").fetchone()[0])
        assert before_blob != after_blob
        assert vconn.execute("SELECT 1 FROM items_vec WHERE item_id = 'item-001'").fetchone() is None
        assert vconn.execute("SELECT COUNT(*) FROM items_vec").fetchone()[0] == 120

    vec_path.unlink()
    monkeypatch.setattr(config, "DB_PATH", db_path)
    store.rebuild_cli()
    with contextlib.closing(store.connect(vec_path)) as vconn:
        assert vconn.execute("SELECT COUNT(*) FROM items_vec").fetchone()[0] == 120


async def test_recall_and_resources_over_fastmcp(env) -> None:
    await call(
        "sql",
        query=(
            "INSERT INTO items(id, kind, title, body) VALUES "
            "('svd-nullspace', 'concept', 'SVD Nullspace', 'Smallest singular vector solves Ax=0')"
        ),
    )
    await call(
        "sql",
        query=(
            "INSERT INTO items(id, kind, title, body) VALUES "
            "('homography', 'concept', 'Homography', 'Planar 3x3 DLT warp; unnormalized pixels raise ERR_DLT_491')"
        ),
    )
    await call(
        "sql",
        query=(
            "INSERT INTO items(id, kind, title, body) VALUES "
            "('robotics-exam', 'goal', 'Robotics Exam', 'Prepare final evaluation checklist')"
        ),
    )
    await call(
        "sql",
        query="INSERT INTO links(src, rel, dst, weight) VALUES ('svd-nullspace', 'requires', 'homography', 0.9)",
    )
    await call(
        "sql",
        query="INSERT INTO links(src, rel, dst, weight) VALUES ('homography', 'requires', 'robotics-exam', 0.85)",
    )
    await call(
        "sql",
        query=(
            "INSERT INTO loops(kind, item_id, text) "
            "VALUES ('open_question', 'homography', 'Check Hartley normalization first')"
        ),
    )
    ep_ret = await call(
        "sql",
        query=(
            "INSERT INTO episodes(kind, source, context, detail) "
            "VALUES ('miss', 'assistant', 'runway-pose.py', 'Telemetry freeze during landing flare') RETURNING id"
        ),
    )
    ep_id = ep_ret["rows"][0]["id"]
    await call(
        "sql",
        query="INSERT INTO episode_items(episode_id, item_id, role) VALUES (?, 'homography', 'tested')",
        params=[ep_id],
    )

    opaque = await call("recall", query="ERR_DLT_491 pixel coords", budget=1800, limit=4)
    assert opaque["items"][0]["id"] == "homography"
    assert [loop["text"] for loop in opaque["open_loops"]] == ["Check Hartley normalization first"]

    ep_pkt = await call("recall", query="telemetry freeze landing flare", budget=1800, limit=1)
    assert [e["id"] for e in ep_pkt["episodes"]] == [ep_id]
    assert "homography" in [it["id"] for it in ep_pkt["items"]]

    exam_pkt = await call("recall", query="robotics exam", budget=1800, limit=1)
    assert exam_pkt["items"][0]["id"] == "robotics-exam"
    assert "homography" in {it["id"] for it in exam_pkt["attached_items"]}
    assert store._estimate_tokens(exam_pkt) <= 1800

    async with Client(build()) as c:
        schema_parts = await c.read_resource("vault://schema")
        views_parts = await c.read_resource("vault://views")
        assert "CREATE TABLE IF NOT EXISTS items" in schema_parts[0].text
        assert "v_study_next" in views_parts[0].text


async def test_auth_keys_gatekeeper_and_live_http(server: str, monkeypatch: pytest.MonkeyPatch) -> None:
    verifier = ApiKeys()
    good = await verifier.verify_token("opencode-key")
    bad = await verifier.verify_token("wrong")
    assert good is not None and good.subject == "opencode" and bad is None
    assert build_auth() is not None

    with monkeypatch.context() as mp:
        mp.setattr(
            "vault_mcp.app.auth.get_access_token",
            lambda: type("T", (), {"claims": {"login": "stranger"}})(),
        )
        gk = Gatekeeper()
        with pytest.raises(ToolError):
            await gk.on_request(None, lambda ctx: None)

    hz = httpx2.get(f"{server}/healthz", timeout=5)
    assert hz.status_code == 200 and hz.text.strip() == "ok"

    init = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
    }
    headers = {"Accept": "application/json, text/event-stream"}
    assert httpx2.post(f"{server}/mcp", json=init, headers=headers, timeout=5).status_code == 401
    assert (
        httpx2.post(
            f"{server}/mcp",
            json=init,
            headers={**headers, "Authorization": "Bearer wrong-key"},
            timeout=5,
        ).status_code
        == 401
    )

    transport = StreamableHttpTransport(f"{server}/mcp", headers={"Authorization": "Bearer opencode-key"})
    async with Client(transport) as client:
        tools = {t.name for t in await client.list_tools()}
        assert tools == {
            "sql", "tx", "observe", "search", "lens", "wake", "recall", "file", "document",
        }
        res = await client.call_tool("sql", {"query": "SELECT 1 AS ok"})
        data = res.structured_content or res.data
        assert data["rows"] == [{"ok": 1}]


async def test_documents_index_read_recall_and_signed_links(env, tmp_path: Path, monkeypatch) -> None:
    root, db_path, vec_path = env
    docs = config.DOCS_ROOT
    (docs / "University").mkdir(parents=True)
    (docs / ".stversions").mkdir()
    (docs / "University" / "thesis-proposal.md").write_text(
        "# Proposal\n\nMonocular drone view 3D object detection with depth priors.\n\n"
        + "\n\n".join(f"Paragraph {i} about evaluation protocols." for i in range(40))
    )
    (docs / "Personal").mkdir()
    (docs / "Personal" / "page.html").write_text("<script>alert(1)</script>")
    (docs / ".stversions" / "old.md").write_text("hidden version")

    assert documents.sync(vec_path) == 1
    assert documents.sync(vec_path) == 0  # unchanged files are skipped
    listed = await call("sql", query="SELECT path, folder, chunks FROM vec.documents")
    assert listed["rows"] == [{"path": "University/thesis-proposal.md", "folder": "University", "chunks": 2}]

    doc = await call("document", path="University/thesis-proposal.md", limit=30)
    assert doc["text"].startswith("# Proposal") and doc["truncated"] and doc["next_offset"] == 30
    assert signing.verify(doc["url"].removeprefix(config.PUBLIC_URL)) == 200
    with pytest.raises(ToolError):
        await call("document", path="../vault/usr/x.sql")
    with pytest.raises(ToolError):
        await call("document", path=".stversions/old.md")

    monkeypatch.setattr(store, "DOC_MIN_SIMILARITY", 0.05)  # hashed test embeddings score lower than Harrier
    pkt = await call("recall", query="monocular drone 3D object detection depth priors", budget=4000)
    assert pkt["documents"][0]["path"] == "University/thesis-proposal.md"
    assert "url" in pkt["documents"][0]

    (docs / "University" / "thesis-proposal.md").unlink()
    assert documents.sync(vec_path) == 1
    assert (await call("sql", query="SELECT count(*) AS n FROM vec.doc_chunks"))["rows"] == [{"n": 0}]
    assert (await call("search", query="monocular", scope="documents"))["documents"] == []


async def test_recall_keeps_room_for_documents_beside_long_items(env, monkeypatch) -> None:
    _, _, vec_path = env
    (config.DOCS_ROOT / "Paperless").mkdir(parents=True)
    (config.DOCS_ROOT / "Paperless" / "bkk-firmus.md").write_text(
        "# BKK firmus membership\n\nStudent health insurance with BKK firmus from 1 November 2024.")
    assert documents.sync(vec_path) == 1
    for i in range(5):  # relevant pages of about 600 tokens each
        body = "Student health insurance notes. " + " ".join(f"insurance-detail-{i}-{n}" for n in range(100))
        await call("sql", query="INSERT INTO items(id, kind, title, body) VALUES (?, 'concept', ?, ?)",
                   params=[f"insurance-{i}", f"Student health insurance {i}", body])
    query = "student health insurance BKK firmus"

    with monkeypatch.context() as mp:
        mp.setattr(store, "_document_hits", lambda *a, **kw: [])  # no relevant passage: items get the whole budget
        alone = await call("recall", query=query, budget=2400)
    assert not alone.get("documents") and len(alone["items"]) >= 2
    full = store._estimate_tokens(alone)  # a budget the items fill exactly, leaving nothing over for a passage

    monkeypatch.setattr(store, "DOC_MIN_SIMILARITY", 0.05)  # hashed test embeddings score lower than Harrier
    pkt = await call("recall", query=query, budget=full)
    assert pkt["items"], "items still come first"
    assert [d["path"] for d in pkt["documents"]] == ["Paperless/bkk-firmus.md"]
    assert store._estimate_tokens(pkt) <= full


async def test_recall_clips_a_passage_after_a_long_first_item(env, monkeypatch) -> None:
    _, _, vec_path = env
    (config.DOCS_ROOT / "Paperless").mkdir(parents=True)
    passage = " ".join(f"Contabo VPS invoice line {n}." for n in range(55))  # about 1,500 characters
    (config.DOCS_ROOT / "Paperless" / "contabo.md").write_text(passage)
    assert documents.sync(vec_path) == 1
    body = "Contabo VPS invoices and costs. " + " ".join(f"cost-{n}" for n in range(300))
    await call("sql", query="INSERT INTO items(id, kind, title, body) VALUES ('contabo', 'concept', 'Contabo VPS', ?)",
               params=[body])
    monkeypatch.setattr(store, "DOC_MIN_SIMILARITY", 0.05)  # hashed test embeddings score lower than Harrier
    query = "Contabo VPS invoice"

    big = await call("recall", query=query, budget=8000)
    assert [d.get("clipped") for d in big["documents"]] == [None]  # room enough: the whole passage

    item_cost = store._estimate_tokens(big["items"][0])
    tight = await call("recall", query=query, budget=item_cost + 250)
    assert [i["id"] for i in tight["items"]][:1] == ["contabo"]  # the first item always comes, over the reserve
    doc = tight["documents"][0]
    assert doc["clipped"] and doc["text"].endswith(" …") and len(doc["text"]) < len(passage)
    assert store._estimate_tokens(tight) <= item_cost + 250


async def test_blob_links_and_verify(env) -> None:
    root, _, _ = env
    put = uploads.store_bytes(b"%PDF-1.4 fake", "x.pdf")
    res = await call("file", action="read", path=put["path"])
    assert res["binary"] and res["url"].startswith(f"{config.PUBLIC_URL}/f/")
    good = res["url"].removeprefix(config.PUBLIC_URL)
    assert signing.verify(good) == 200
    assert signing.verify(good.replace("s=", "s=x")) == 403
    assert signing.verify("/f/" + "0" * 16 + "/x?e=1&s=abc") == 403
    expired = signing.blob_link(put["path"], "x.pdf", ttl=-10).removeprefix(config.PUBLIC_URL)
    assert signing.verify(expired) == 410


async def test_long_body_round_trips_through_sql_unclipped(env) -> None:
    body = "## Seen\n\n" + "\n".join(f"- wg-{i:05d}" for i in range(2000))  # ~22 KB, like a long watch list
    await call("sql", query="INSERT INTO items(id, kind, title, body) VALUES ('watch', 'goal', 'Watch', ?)",
               params=[body])
    got = (await call("sql", query="SELECT body FROM items WHERE id = 'watch'"))["rows"][0]["body"]
    assert got == body


async def test_upload_links_stream_into_blobs(server: str, env, monkeypatch) -> None:
    root, _, _ = env
    transport = StreamableHttpTransport(f"{server}/mcp", headers={"Authorization": "Bearer opencode-key"})
    async with Client(transport) as client:
        res = await client.call_tool("file", {"action": "upload_link", "name": "Lio contract.pdf"})
        link = res.structured_content or res.data
    assert link["curl"].startswith("curl -fsS -T 'Lio contract.pdf' ")
    target = link["put_url"].replace("{filename}", "Lio%20contract.pdf")
    body = b"%PDF-1.7 " + b"x" * 300_000

    up = httpx2.put(target, content=body, timeout=10)
    assert up.status_code == 201, up.text
    info = up.json()
    assert info["path"].startswith("blobs/") and info["path"].endswith(".pdf")
    assert info["size"] == len(body) and info["mime"] == "application/pdf" and info["filename"] == "Lio contract.pdf"
    assert (root / info["path"]).read_bytes() == body
    assert signing.verify(info["url"].removeprefix(config.PUBLIC_URL)) == 200
    assert not list((root / ".incoming").glob("*.part"))

    again = httpx2.put(link["put_url"].replace("{filename}", "copy.pdf"), content=body, timeout=10)
    assert again.status_code == 200 and again.json()["duplicate"]  # one link, many files; same bytes, same blob

    forged = target.replace("s=", "s=AA")
    assert httpx2.put(forged, content=b"x", timeout=10).status_code == 403
    expired, _ = signing.upload_link("ab" * 12, ttl=-5)
    assert httpx2.put(expired.replace("{filename}", "x.txt"), content=b"x", timeout=10).status_code == 410

    monkeypatch.setattr(config, "UPLOAD_MAX_BYTES", 1000)
    assert httpx2.put(target, content=b"y" * 5000, timeout=10).status_code == 413
    monkeypatch.setattr(config, "UPLOAD_MAX_BYTES", 10**9)
    monkeypatch.setattr(config, "QUOTA_BYTES", 400_000)
    assert httpx2.put(target, content=b"z" * 200_000, timeout=10).status_code == 413


async def test_fetch_refuses_private_addresses(env) -> None:
    for url in ("http://127.0.0.1:8000/healthz", "http://localhost/x", "file:///etc/passwd", "http://10.0.0.1/a"):
        with pytest.raises(ToolError):
            await call("file", action="fetch", url=url)


@pytest.mark.anyio
async def test_ledger_observe_lens_wake_and_tx(env) -> None:
    _, db_path, _ = env
    with contextlib.closing(store.connect(db_path)) as conn:
        _insert_item(conn, "flat", "project", body="Rent: 780 EUR.")
        _insert_item(conn, "landlord", "person")

    mine = await call("observe", detail="I want the hallway painted white.", source="user", items=["flat"])
    known = await call("observe", detail="Rent goes up to 825 EUR from September.", source="email", actor="Brenner",
                       address="Brenner@Example.org", items={"flat": "about", "landlord": "person", "nope": "about"})
    cold = await call("observe", detail="Rent in this building is 600 EUR.", source="email", actor="ImmoRadar",
                      address="news@immoradar.example", items=["flat"])
    assert known["bound"] == ["flat", "landlord"] and known["unknown_items"] == ["nope"]

    # the lens shows everything newer than the page first
    view = await call("lens", item_id="flat")
    assert [e["id"] for e in view["newer_episodes"]] == [mine["episode_id"], known["episode_id"], cold["episode_id"]]
    assert view["note"].startswith("3 episode(s) are newer") and view["page"] == "Rent: 780 EUR."
    assert next(e for e in view["newer_episodes"] if e["id"] == known["episode_id"])["address"] == "brenner@example.org"
    assert "trust" not in view["newer_episodes"][0] and "uri" not in view["newer_episodes"][0]
    pkt = await call("recall", query="flat rent", budget=1800, limit=2)
    assert next(it for it in pkt["items"] if it["id"] == "flat")["newer_episodes"] == 3

    # the ledger cannot be edited or deleted
    with pytest.raises(ToolError, match="append-only"):
        await call("sql", query="UPDATE episodes SET detail = 'x' WHERE id = ?", params=[cold["episode_id"]])
    with pytest.raises(ToolError, match="append-only"):
        await call("sql", query="DELETE FROM episodes WHERE id = ?", params=[cold["episode_id"]])

    # a whole-page write keeps the old page and brings the page up to the ledger
    await call("sql", query="UPDATE items SET body = 'Rent: 825 EUR since September.' WHERE id = 'flat'")
    view = await call("lens", item_id="flat")
    assert "newer_episodes" not in view and "note" not in view and len(view["earlier_episodes"]) == 3
    with contextlib.closing(store.connect(db_path)) as conn:
        assert conn.execute("SELECT body FROM item_revisions WHERE item_id = 'flat'").fetchone()[0] == "Rent: 780 EUR."

    # tx: all or nothing, and a later statement can use an earlier result
    done = await call("tx", statements=[
        {"query": "INSERT INTO loops(kind, text, item_id, counterparty_id, due_at) VALUES "
                  "('commitment', 'Send Brenner the signed addendum', 'flat', 'landlord', ?) RETURNING id",
         "params": [_iso_days_ago(0.01)]},
        {"query": "INSERT INTO outbox(title, loop_id, dedup_key) VALUES ('Addendum due', ?, 'addendum')",
         "params": ["$0.id"]},
    ])
    loop_id = done["results"][0]["rows"][0]["id"]
    with pytest.raises(ToolError, match="statement 1"):
        await call("tx", statements=["INSERT INTO agent_notes(name, body) VALUES ('now', 'draft')",
                                     "INSERT INTO outbox(title, dedup_key) VALUES ('again', 'addendum')"])
    with contextlib.closing(store.connect(db_path)) as conn:
        assert conn.execute("SELECT count(*) FROM agent_notes").fetchone()[0] == 0
        assert conn.execute("SELECT loop_id FROM outbox").fetchone()[0] == loop_id

    # wake: pending until advanced, then quiet; the agent's own episodes do not wake it
    peek = await call("wake")
    assert peek["pending"] and peek["counts"] == {"new_episodes": 3, "due_loops": 1, "approved_proposals": 0}
    packet = await call("wake", advance=True)
    assert [e["id"] for e in packet["new_episodes"]] == [mine["episode_id"], known["episode_id"], cold["episode_id"]]
    assert [loop["id"] for loop in packet["due_loops"]] == [loop_id] and packet["notes"] == ""
    assert packet["recently_told"][0]["title"] == "Addendum due"
    await call("observe", detail="Told Andrii about the addendum.", source="collaborator", items=["flat"])
    assert (await call("wake"))["pending"] is False

    # a proposal wakes the agent only once Andrii approved it, and only once
    await call("sql", query="INSERT INTO proposals(title, execute) VALUES ('Send the addendum', 'Send draft 12')")
    assert (await call("wake"))["pending"] is False
    await call("sql", query="UPDATE proposals SET status = 'approved', answer = 'go' WHERE id = 1")
    packet = await call("wake", advance=True)
    assert [(p["id"], p["answer"]) for p in packet["approved_proposals"]] == [(1, "go")]
    assert (await call("wake"))["pending"] is False
    await call("sql", query="UPDATE proposals SET status = 'done', result = 'sent' WHERE id = 1")
    with contextlib.closing(store.connect(db_path)) as conn:
        row = conn.execute("SELECT decided_at, closed_at FROM proposals").fetchone()
        assert row["decided_at"] is not None and row["closed_at"] is not None
    await call("sql", query="UPDATE loops SET status = 'done' WHERE id = ?", params=[loop_id])
    with contextlib.closing(store.connect(db_path)) as conn:
        assert conn.execute("SELECT closed_at FROM loops WHERE id = ?", (loop_id,)).fetchone()[0] is not None


def test_migration_moves_cues_into_loops(tmp_path: Path) -> None:
    db_path = tmp_path / "old.db"
    first = tmp_path / "m1"
    first.mkdir()
    shutil.copy(store.MIGRATIONS_DIR / "001-initial.sql", first)
    with contextlib.closing(store.connect(db_path)) as conn:
        assert store.apply_migrations(conn, migrations_dir=first) == 1
        _insert_item(conn, "thesis", "project")
        ep = _insert_episode(conn, "note", _iso_days_ago(2), [("thesis", "about")], source="email", detail="x")
        conn.execute("INSERT INTO cursors(name, pos) VALUES ('sleep:nrem', ?)", (str(ep),))
        conn.execute("INSERT INTO cues(trigger_kind, item_id, due_at, action) "
                     "VALUES ('time', 'thesis', '2027-01-05', 'Send draft')")
        conn.execute("INSERT INTO cues(trigger_kind, item_id, on_item_id, action, status) "
                     "VALUES ('event', 'thesis', 'thesis', 'Open question: print or digital?', 'done')")
        conn.execute("INSERT INTO cues(trigger_kind, on_item_id, action, status) "
                     "VALUES ('event', 'thesis', 'Old', 'dismissed')")
        assert store.apply_migrations(conn) == 8
        rows = [tuple(r) for r in conn.execute("SELECT kind, text, item_id, due_at, status FROM loops ORDER BY id")]
        assert rows == [("reminder", "Send draft", "thesis", "2027-01-05", "open"),
                        ("open_question", "Open question: print or digital?", "thesis", None, "done"),
                        ("reminder", "Old", "thesis", None, "dropped")]
        assert conn.execute("SELECT compiled_through FROM items").fetchone()[0] == ep
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'cues'").fetchone() is None
        assert conn.execute("SELECT 1 FROM cursors WHERE name IN ('sleep:nrem', 'sleep:shy')").fetchone() is None


async def test_fts5_search_lens_related_and_recall_doc_fts(env, monkeypatch: pytest.MonkeyPatch) -> None:
    _, db_path, vec_path = env
    await call("sql", query="INSERT INTO items(id, kind, title, body) VALUES ('dlt', 'project', 'DLT Calibration', "
                            "'Camera homography pipeline with ERR_DLT_491 guard.')")
    bound = await call("observe", detail="Checked ERR_DLT_491 on 2026-12-09 in logs/run1.", source="user",
                       context="Calibration check", items=["dlt"])
    unbound = await call("observe", detail="Calibration log mentioned DLT threshold drift on 2026-12-09.",
                         source="assistant", context="Afternoon review")
    await call("sql", query="INSERT INTO episodes(kind, source, context, detail) "
                            "VALUES ('sleep', 'sleep', 'nightly', 'Calibration sleep summary')")

    (config.DOCS_ROOT / "Manuals").mkdir(parents=True)
    (config.DOCS_ROOT / "Manuals" / "dlt-guide.md").write_text("Handle ERR_DLT_491 by normalizing coordinates.")
    assert documents.sync(vec_path) == 1

    # Punctuated FTS5 queries (underscores, dates, paths) must never raise syntax errors and sleep rows stay hidden.
    for q in ("ERR_DLT_491", "2026-12-09", "logs/run1", "Calibration"):
        res = await call("search", query=q)
        assert all(ep["kind"] != "sleep" for ep in res["episodes"])
    s_code = await call("search", query="ERR_DLT_491")
    assert [e["id"] for e in s_code["episodes"]] == [bound["episode_id"]]
    assert [it["id"] for it in s_code["items"]] == ["dlt"]
    assert [d["path"] for d in s_code["documents"]] == ["Manuals/dlt-guide.md"]

    # lens lists unbound possibly_related episodes via FTS5.
    view = await call("lens", item_id="dlt")
    assert "earlier_episodes" not in view
    assert [e["id"] for e in view["possibly_related"]] == [unbound["episode_id"]]

    # recall finds exact lexical document match via doc_chunks_fts even when vector threshold is unreachable.
    monkeypatch.setattr(store, "DOC_MIN_SIMILARITY", 1.01)
    pkt = await call("recall", query="ERR_DLT_491", budget=2000)
    assert [d["path"] for d in pkt["documents"]] == ["Manuals/dlt-guide.md"]

    # Snapshot compatibility: integrity_check, foreign_key_check, and counting all non-sqlite_% tables.
    with contextlib.closing(store.connect(db_path)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        counts = {t: conn.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0] for t in tables}
        assert counts["episodes"] >= 3 and counts["episodes_fts"] >= 3 and counts["items_fts"] >= 1


def test_vault_cli_round_trip(server: str, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    import json

    from vault_mcp import cli

    monkeypatch.setenv("VAULT_MCP_URL", f"{server}/mcp")
    monkeypatch.setenv("VAULT_MCP_TOKEN", "opencode-key")

    r = cli.main([
        "sql",
        "INSERT INTO items(id, kind, title, body) VALUES ('cli-proj', 'project', 'CLI Project', 'Seed')",
    ])
    assert r == 0
    capsys.readouterr()

    assert cli.main(["observe", "Tested CLI round-trip on 2026-12-03.", "--item", "cli-proj", "--source", "user"]) == 0
    obs = json.loads(capsys.readouterr().out)
    assert obs["bound"] == ["cli-proj"] and set(obs) == {"episode_id", "bound"}

    assert cli.main(["search", "round-trip", "--scope", "episodes"]) == 0
    sr = json.loads(capsys.readouterr().out)
    assert len(sr["episodes"]) == 1

    assert cli.main(["lens", "cli-proj"]) == 0
    ln = json.loads(capsys.readouterr().out)
    assert ln["id"] == "cli-proj" and len(ln["newer_episodes"]) == 1

    assert cli.main(["loops"]) == 0
    lp = json.loads(capsys.readouterr().out)
    assert lp["rows"] == []


def test_init_db_rebuilds_doc_chunks_fts_on_upgrade(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "vault.db"
    vec_path = tmp_path / "vectors.db"
    views_dir = tmp_path / "views"
    views_dir.mkdir()
    monkeypatch.setattr(config, "LINK_SECRET", "test-link-secret")
    monkeypatch.setattr(config, "PUBLIC_URL", "https://vault.example")

    # Simulate pre-FTS vectors.db that already has documents + doc_chunks but no doc_chunks_fts.
    with contextlib.closing(sqlite3.connect(str(vec_path))) as vc:
        vc.executescript(
            """
            CREATE TABLE documents (
              path TEXT PRIMARY KEY, folder TEXT NOT NULL, name TEXT NOT NULL, media TEXT NOT NULL,
              mime TEXT NOT NULL, size INTEGER NOT NULL, mtime REAL NOT NULL, sha256 TEXT NOT NULL,
              model TEXT NOT NULL, chunks INTEGER NOT NULL DEFAULT 0
            ) STRICT;
            CREATE TABLE doc_chunks (
              path TEXT NOT NULL REFERENCES documents(path) ON DELETE CASCADE,
              chunk INTEGER NOT NULL, text TEXT NOT NULL, embedding BLOB NOT NULL,
              PRIMARY KEY (path, chunk)
            ) STRICT;
            INSERT INTO documents VALUES ('Paperless/tax.md', 'Paperless', 'tax.md', 'document',
                                          'text/markdown', 42, 1.0, 'abc', 'test', 1);
            INSERT INTO doc_chunks VALUES ('Paperless/tax.md', 0, 'Steuererklaerung TUM receipt 2026', zeroblob(16));
            """
        )

    store.init_db(db_path, views_dir=views_dir, vec_db_path=vec_path)
    res = store.search(db_path, "Steuererklaerung", scope="documents", vec_db_path=vec_path)
    assert [d["path"] for d in res["documents"]] == ["Paperless/tax.md"]


async def test_search_and_recall_respect_supersession(env) -> None:
    await call("sql", query="INSERT INTO items(id, kind, title, body) VALUES "
                            "('widget', 'concept', 'Widget', 'The widget is red.')")
    old = await call("observe", detail="The widget is red, I checked it.", context="Widget check",
                     source="user", items=["widget"])
    new = await call(
        "observe",
        detail=f"Correction to episode {old['episode_id']}: the widget is blue, not red.",
        context="Correction: the widget is blue, not red",
        source="user", kind="decision", items=["widget"],
    )

    found = await call("search", query="widget red")
    assert old["episode_id"] not in [e["id"] for e in found["episodes"]]
    assert new["episode_id"] in [e["id"] for e in found["episodes"]]
    stale = next(e for e in found["superseded_episodes"] if e["id"] == old["episode_id"])
    assert stale["stale"] is True and new["episode_id"] in stale["superseded_by"]
    fixed = next(e for e in found["episodes"] if e["id"] == new["episode_id"])
    assert fixed["supersedes"] == [old["episode_id"]]

    packet = await call("recall", query="what color is the widget", budget=1200, limit=3)
    ids = [e["id"] for e in packet["episodes"]]
    assert new["episode_id"] in ids and old["episode_id"] not in ids
    assert packet["episodes"][0].get("supersedes") == [old["episode_id"]]
    item = next(i for i in packet["items"] if i["id"] == "widget")
    assert item.get("stale") is True and item.get("newer_episodes") >= 1
    assert "body" not in item and item.get("page_omitted") is True
    assert store._estimate_tokens(packet) <= 1200


async def test_recall_caps_pages_matches_loops_and_downweights_sources(env) -> None:
    huge = "Widget blue notes. " + " ".join(f"widget-detail-{n}" for n in range(700))
    await call("sql", query="INSERT INTO items(id, kind, title, body, compiled_through) VALUES "
                            "('widget', 'concept', 'Widget', ?, 0)", params=[huge])
    ep = await call("observe", detail="Latest widget state: the widget is blue after the swap.",
                    source="user", items=["widget"])
    await call("sql", query="UPDATE items SET body = ?, compiled_through = ? WHERE id = 'widget'",
               params=[huge, ep["episode_id"]])
    await call("sql", query="INSERT INTO loops(kind, item_id, text) VALUES "
                            "('reminder', 'widget', 'Mon 21 Dec: widget flight ICN 09:50 to CDG')")
    source_body = "Health insurance policy email. " + " ".join(f"policy-{n}" for n in range(400))
    await call("sql", query="INSERT INTO items(id, kind, title, body) VALUES "
                            "('health-letter', 'source', 'Health insurance policy email', ?)", params=[source_body])
    await call("sql", query="INSERT INTO items(id, kind, title, body) VALUES "
                            "('health-cover', 'concept', 'Health insurance cover', 'My health insurance cover.')")

    packet = await call("recall", query="widget flight Monday blue", budget=1200, limit=4)
    assert ep["episode_id"] in [e["id"] for e in packet["episodes"]]
    widget = next(i for i in packet["items"] if i["id"] == "widget")
    assert widget.get("clipped") is True and len(widget["body"]) < len(huge)
    assert any("widget flight" in loop["text"] for loop in packet["open_loops"])
    assert store._estimate_tokens(packet) <= 1200

    health = await call("recall", query="health insurance policy", budget=1200, limit=4)
    assert health["items"][0]["id"] == "health-cover"
    assert "health-letter" not in [i["id"] for i in health["items"][:1]]
