"""SQLite store for Vault: two-DB split (vault.db + rebuildable int8 vectors.db)."""
from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from . import config, documents, embed, signing

CELL_MAX = 50_000  # above any item body, so a read-modify-write never round-trips a clipped value
SYNC_BATCH = 32  # vector rows committed per transaction, so a long first sync survives a restart
RESULT_MAX = 100_000
ROW_LIMIT_MAX = 100

SQL_DIR = Path(__file__).resolve().parent / "sql"
MIGRATIONS_DIR = SQL_DIR / "migrations"
VEC_SCHEMA_PATH = SQL_DIR / "vectors.sql"
BUILTIN_VIEWS_DIR = SQL_DIR / "views"

_ALLOW_ACTIONS = {
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_INSERT,
    sqlite3.SQLITE_UPDATE,
    sqlite3.SQLITE_DELETE,
    sqlite3.SQLITE_FUNCTION,
    sqlite3.SQLITE_RECURSIVE,
    sqlite3.SQLITE_TRANSACTION,
}
_WRITE_ACTIONS = {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE}
_SAFE_PRAGMAS = {"table_info", "table_xinfo", "index_list", "index_info", "data_version", "foreign_keys"}
_ATTACH_RELS = ("requires", "contradicts", "part_of", "relates")
_OPAQUE_DELIM_RE = re.compile(r"\b[A-Za-z0-9]+(?:[-_./:][A-Za-z0-9]+)+\b")
_OPAQUE_ALNUM_RE = re.compile(r"\b(?=[A-Za-z0-9]*[0-9])(?=[A-Za-z0-9]*[A-Za-z])[A-Za-z0-9]{4,}\b")
_VEC_SYNC_LOCK = threading.Lock()


def _authorizer(action: int, arg1: Any, arg2: Any, db_name: Any, source: Any) -> int:
    if action in _ALLOW_ACTIONS:
        if action in _WRITE_ACTIONS and (
            db_name == "vec" or arg1 in ("sqlite_schema", "sqlite_master")
        ):
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_PRAGMA and arg1 in _SAFE_PRAGMAS:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def register_functions(conn: sqlite3.Connection) -> None:
    """Register `embed(text)` and `cosine(a, b)` UDFs on the SQLite connection."""
    conn.create_function("embed", 1, embed.query, deterministic=True)
    conn.create_function("cosine", 2, embed.cosine, deterministic=True)


def _configure_conn(conn: sqlite3.Connection) -> None:
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute("PRAGMA cache_size = -16000")


def connect(
    db_path: Path | str | None = None,
    *,
    vec_db_path: Path | str | None = None,
    attach_vectors: bool = False,
) -> sqlite3.Connection:
    """Open WAL connection with foreign_keys=ON, busy_timeout=5000, and vector UDFs."""
    target = Path(db_path) if db_path is not None else config.DB_PATH
    conn = sqlite3.connect(str(target), timeout=5.0, isolation_level=None)
    _configure_conn(conn)
    register_functions(conn)
    if attach_vectors:
        vpath = config.vec_db_path(target) if vec_db_path is None else Path(vec_db_path)
        if vpath.exists():
            conn.execute("ATTACH DATABASE ? AS vec", (str(vpath),))
    return conn


def apply_migrations(conn: sqlite3.Connection, migrations_dir: Path | None = None) -> int:
    """Apply numbered forward-only SQL migrations (`001-*.sql`, ...) tracked by PRAGMA user_version."""
    mdir = migrations_dir or MIGRATIONS_DIR
    current = int(conn.execute("PRAGMA user_version").fetchone()[0])
    files = sorted(p for p in mdir.glob("[0-9][0-9][0-9]-*.sql") if p.is_file())
    for path in files:
        ver = int(path.name.split("-", 1)[0])
        if ver <= current:
            continue
        sql_text = path.read_text(encoding="utf-8")
        # A table rebuild (dropping and recreating a parent such as `episodes`) must not cascade into its children
        # while the rows are copied. FK enforcement is a no-op inside a transaction, so it goes off around the
        # script and the result is checked before the migration is accepted.
        conn.execute("PRAGMA foreign_keys = OFF")
        try:
            # No COMMIT in the script: the foreign-key check must run before the migration is accepted, and a
            # violation must roll the whole script back (SQLite's documented 12-step rebuild order).
            conn.executescript(f"BEGIN;\n{sql_text}\nPRAGMA user_version = {ver};")
            violations = conn.execute("PRAGMA foreign_key_check").fetchall()
            if violations:
                raise sqlite3.IntegrityError(
                    f"migration {path.name} left foreign key violations: {[tuple(v) for v in violations[:5]]}"
                )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.execute("PRAGMA foreign_keys = ON")
        current = ver
    return current


def _apply_view_dir(conn: sqlite3.Connection, vdir: Path) -> None:
    if not vdir.is_dir():
        return
    for sql_file in sorted(vdir.glob("*.sql")):
        conn.executescript(sql_file.read_text(encoding="utf-8"))


def reload_views(db_path: Path | str | None = None, views_dir: Path | None = None) -> None:
    """Reload packaged SQL views and overlay userspace views from `$VAULT_ROOT/usr/views/*.sql`."""
    target = Path(db_path) if db_path is not None else config.DB_PATH
    vdir = views_dir if views_dir is not None else config.VIEWS_DIR
    with contextlib.closing(connect(target)) as conn:
        _apply_view_dir(conn, BUILTIN_VIEWS_DIR)
        if vdir.resolve() != BUILTIN_VIEWS_DIR.resolve():
            _apply_view_dir(conn, vdir)
        conn.execute("PRAGMA foreign_keys = ON")


def init_db(
    db_path: Path | str | None = None,
    *,
    migrations_dir: Path | None = None,
    views_dir: Path | None = None,
    vec_db_path: Path | str | None = None,
    vec_schema_path: Path | None = None,
) -> int:
    """Initialize canonical vault.db migrations + views and rebuildable vectors.db."""
    db_file = Path(db_path) if db_path is not None else config.DB_PATH
    db_file.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(connect(db_file)) as conn:
        version = apply_migrations(conn, migrations_dir=migrations_dir)
    reload_views(db_file, views_dir=views_dir)

    vpath = config.vec_db_path(db_path) if vec_db_path is None else Path(vec_db_path)
    vpath.parent.mkdir(parents=True, exist_ok=True)
    vec_schema = (vec_schema_path or VEC_SCHEMA_PATH).read_text(encoding="utf-8")
    with contextlib.closing(sqlite3.connect(str(vpath), timeout=5.0, isolation_level=None)) as vc:
        vc.execute("PRAGMA journal_mode = WAL")
        vc.execute("PRAGMA synchronous = NORMAL")
        vc.execute("PRAGMA busy_timeout = 5000")
        vc.executescript(vec_schema)
        chunks_n = vc.execute("SELECT count(*) FROM doc_chunks").fetchone()[0]
        fts_n = vc.execute("SELECT count(*) FROM doc_chunks_fts_docsize").fetchone()[0]
        if chunks_n > 0 and fts_n != chunks_n:
            vc.execute("INSERT INTO doc_chunks_fts(doc_chunks_fts) VALUES('rebuild')")
    return version


def schema_text() -> str:
    """Return canonical DDL across migrations and vectors schema."""
    parts = [p.read_text(encoding="utf-8") for p in sorted(MIGRATIONS_DIR.glob("[0-9][0-9][0-9]-*.sql"))]
    parts.append(VEC_SCHEMA_PATH.read_text(encoding="utf-8"))
    return "\n\n".join(parts)


def views_text(db_path: Path | str | None = None) -> str:
    """Return currently active SQL view definitions from vault.db."""
    with contextlib.closing(connect(db_path)) as conn:
        rows = conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'view' ORDER BY name"
        ).fetchall()
    return "\n\n".join(f"-- {r['name']}\n{r['sql']};" for r in rows if r["sql"])


def _content_digest(parts: tuple[str, ...]) -> bytes:
    h = hashlib.blake2b(digest_size=16)
    for part in parts:
        h.update(part.encode("utf-8"))
        h.update(b"\x00")
    return h.digest()


def _sync_vectors_conn(conn: sqlite3.Connection, vec_conn: sqlite3.Connection) -> int:
    """Delta-sync int8 embeddings in `vec_conn` from `conn` using blake2b content_hash, in small batches."""
    model = embed.model_id()
    written = 0

    existing_items = {
        r["item_id"]: (r["model"], bytes(r["content_hash"]))
        for r in vec_conn.execute("SELECT item_id, model, content_hash FROM items_vec").fetchall()
    }
    live_items = conn.execute("SELECT id, kind, title, body FROM items").fetchall()
    existing_eps = {
        r["episode_id"]: (r["model"], bytes(r["content_hash"]))
        for r in vec_conn.execute("SELECT episode_id, model, content_hash FROM episodes_vec").fetchall()
    }
    live_eps = conn.execute("SELECT id, source, kind, context, detail FROM episodes").fetchall()

    def flush(sql: str, rows: list[tuple]) -> None:
        if not rows:
            return
        vec_conn.execute("BEGIN")
        try:
            vec_conn.executemany(sql, rows)
            vec_conn.execute("COMMIT")
        except Exception:
            if vec_conn.in_transaction:
                vec_conn.execute("ROLLBACK")
            raise
        rows.clear()

    item_sql = """
        INSERT INTO items_vec(item_id, model, content_hash, embedding) VALUES (?, ?, ?, ?)
        ON CONFLICT(item_id) DO UPDATE SET
          model = excluded.model, content_hash = excluded.content_hash, embedding = excluded.embedding
    """
    ep_sql = """
        INSERT INTO episodes_vec(episode_id, model, content_hash, embedding) VALUES (?, ?, ?, ?)
        ON CONFLICT(episode_id) DO UPDATE SET
          model = excluded.model, content_hash = excluded.content_hash, embedding = excluded.embedding
    """

    live_item_ids = {r["id"] for r in live_items}
    stale_items = [(iid,) for iid in existing_items if iid not in live_item_ids]
    written += len(stale_items)
    flush("DELETE FROM items_vec WHERE item_id = ?", stale_items)
    batch: list[tuple] = []
    for r in live_items:
        digest = _content_digest((r["kind"], r["title"], r["body"]))
        if existing_items.get(r["id"]) != (model, digest):
            batch.append((r["id"], model, digest, embed.passage_int8(f"{r['kind']} {r['title']}", r["body"])))
            written += 1
            if len(batch) >= SYNC_BATCH:
                flush(item_sql, batch)
    flush(item_sql, batch)

    live_ep_ids = {int(r["id"]) for r in live_eps}
    stale_eps = [(eid,) for eid in existing_eps if eid not in live_ep_ids]
    written += len(stale_eps)
    flush("DELETE FROM episodes_vec WHERE episode_id = ?", stale_eps)
    for r in live_eps:
        eid = int(r["id"])
        digest = _content_digest((r["source"], r["kind"], r["context"], r["detail"]))
        if existing_eps.get(eid) != (model, digest):
            batch.append((eid, model, digest, embed.passage_int8(f"{r['source']} {r['kind']} {r['context']}",
                                                                r["detail"])))
            written += 1
            if len(batch) >= SYNC_BATCH:
                flush(ep_sql, batch)
    flush(ep_sql, batch)
    return written


def sync_vectors(db_path: Path | str | None = None, vec_db_path: Path | str | None = None) -> int:
    """Delta-sync `vectors.db` (`items_vec` & `episodes_vec`) against `vault.db`."""
    target = Path(db_path) if db_path is not None else config.DB_PATH
    vpath = config.vec_db_path(db_path) if vec_db_path is None else Path(vec_db_path)
    with _VEC_SYNC_LOCK:
        if not vpath.exists():
            vec_schema = VEC_SCHEMA_PATH.read_text(encoding="utf-8")
            vpath.parent.mkdir(parents=True, exist_ok=True)
            with contextlib.closing(sqlite3.connect(str(vpath), timeout=5.0, isolation_level=None)) as vc:
                vc.execute("PRAGMA journal_mode = WAL")
                vc.executescript(vec_schema)
        with (
            contextlib.closing(connect(target)) as conn,
            contextlib.closing(sqlite3.connect(str(vpath), timeout=5.0, isolation_level=None)) as vec_conn,
        ):
            vec_conn.row_factory = sqlite3.Row
            vec_conn.execute("PRAGMA journal_mode = WAL")
            vec_conn.execute("PRAGMA synchronous = NORMAL")
            vec_conn.execute("PRAGMA busy_timeout = 5000")
            return _sync_vectors_conn(conn, vec_conn)


def rebuild_vectors(
    db_path: Path | str | None = None,
    vec_db_path: Path | str | None = None,
    *,
    vec_schema_path: Path | None = None,
) -> int:
    """Drop and recreate rebuildable `vectors.db` completely from canonical `vault.db`."""
    target = Path(db_path) if db_path is not None else config.DB_PATH
    vpath = config.vec_db_path(db_path) if vec_db_path is None else Path(vec_db_path)
    vpath.parent.mkdir(parents=True, exist_ok=True)
    vec_schema = (vec_schema_path or VEC_SCHEMA_PATH).read_text(encoding="utf-8")
    with _VEC_SYNC_LOCK:
        with (
            contextlib.closing(connect(target)) as conn,
            contextlib.closing(sqlite3.connect(str(vpath), timeout=5.0, isolation_level=None)) as vec_conn,
        ):
            vec_conn.row_factory = sqlite3.Row
            vec_conn.execute("PRAGMA journal_mode = WAL")
            vec_conn.execute("PRAGMA synchronous = NORMAL")
            vec_conn.execute("PRAGMA busy_timeout = 5000")
            vec_conn.executescript(
                "DROP TABLE IF EXISTS items_vec; DROP TABLE IF EXISTS episodes_vec;\n" + vec_schema
            )
            return _sync_vectors_conn(conn, vec_conn)


def rebuild_cli() -> None:
    """CLI entrypoint (`vault-rebuild-vectors`) for rebuilding `vectors.db`."""
    init_db()
    count = rebuild_vectors()
    docs = documents.sync(config.vec_db_path(), force=True)
    print(f"rebuilt vectors.db: {count} rows and {docs} documents encoded ({embed.model_id()})")


def _encode_cursor(offset: int) -> str:
    return base64.urlsafe_b64encode(str(offset).encode("ascii")).decode("ascii")


def _decode_cursor(cursor: str | None) -> int:
    if not cursor:
        return 0
    try:
        return max(0, int(base64.urlsafe_b64decode(cursor.encode("ascii")).decode("ascii")))
    except Exception as err:
        raise ValueError("invalid pagination cursor") from err


def _clip_cell(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"<{len(value)} bytes>"
    if isinstance(value, str) and len(value) > CELL_MAX:
        return value[:CELL_MAX] + f"... [{len(value) - CELL_MAX} more chars]"
    return value


def run_sql(
    db_path: Path | str | None,
    query: str,
    params: list[Any] | dict[str, Any] | None = None,
    limit: int = ROW_LIMIT_MAX,
    cursor: str | None = None,
    *,
    vec_db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Execute one SQL statement with timeout, authorizer (vec read-only), 100-row cap, and delta sync."""
    target = Path(db_path) if db_path is not None else config.DB_PATH
    vpath = config.vec_db_path(db_path) if vec_db_path is None else Path(vec_db_path)
    offset = _decode_cursor(cursor)
    cap = max(1, min(limit, ROW_LIMIT_MAX))

    with contextlib.closing(connect(target, vec_db_path=vpath, attach_vectors=True)) as conn:
        before_changes = conn.total_changes
        conn.set_authorizer(_authorizer)
        deadline = time.monotonic() + config.SQL_TIMEOUT_SECONDS
        conn.set_progress_handler(lambda: time.monotonic() > deadline, 10_000)

        try:
            cur = conn.execute(query, params if params is not None else [])
        except sqlite3.OperationalError as err:
            msg = str(err)
            if "interrupted" in msg:
                raise ValueError(f"query timed out after {config.SQL_TIMEOUT_SECONDS:g}s") from None
            if "not authorized" in msg or "authorization denied" in msg:
                raise ValueError(f"SQL operation not permitted: {msg}") from None
            raise ValueError(f"SQL error: {msg}") from None
        except (sqlite3.IntegrityError, sqlite3.ProgrammingError, sqlite3.DatabaseError) as err:
            raise ValueError(f"SQL error: {err}") from None
        finally:
            conn.set_progress_handler(None, 0)
            conn.set_authorizer(None)

        if cur.description is None:
            changed = conn.total_changes - before_changes
            rows_affected = cur.rowcount if cur.rowcount >= 0 else changed
            cur.close()
            vec_synced = 0
            if changed > 0:
                if vpath.exists():
                    conn.execute("DETACH DATABASE vec")
                vec_synced = sync_vectors(target, vec_db_path=vpath)
            return {
                "columns": [],
                "rows": [],
                "rows_affected": rows_affected,
                "vectors_synced": vec_synced,
                "truncated": False,
                "next_cursor": None,
            }

        columns = [d[0] for d in cur.description]
        for _ in range(offset):
            if cur.fetchone() is None:
                break

        rows: list[dict[str, Any]] = []
        total_chars = 0
        more = False
        for raw in cur.fetchmany(cap + 1):
            row = {col: _clip_cell(val) for col, val in zip(columns, raw, strict=True)}
            row_chars = sum(len(str(v)) for v in row.values())
            if len(rows) == cap or (rows and total_chars + row_chars > RESULT_MAX):
                more = True
                break
            rows.append(row)
            total_chars += row_chars

        changed = conn.total_changes - before_changes
        cur.close()
        if changed > 0:
            if vpath.exists():
                conn.execute("DETACH DATABASE vec")
            sync_vectors(target, vec_db_path=vpath)

        return {
            "columns": columns,
            "rows": rows,
            "truncated": more,
            "next_cursor": _encode_cursor(offset + len(rows)) if more else None,
        }


def _estimate_tokens(obj: Any) -> int:
    return max(1, len(json.dumps(obj, ensure_ascii=True)) // 4)


def _opaque_tokens(query_text: str) -> list[str]:
    seen: list[str] = []
    for rx in (_OPAQUE_DELIM_RE, _OPAQUE_ALNUM_RE):
        for tok in rx.findall(query_text):
            if tok not in seen:
                seen.append(tok)
    return seen


def _like_pattern(token: str) -> str:
    escaped = token.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


# Harrier scores on the live vault (2026-11-30): passages of the document a query is about 0.51-0.70, the best
# passage for queries no document answers 0.38-0.50.
DOC_MIN_SIMILARITY = 0.5
DOC_BUDGET_SHARE = 0.25  # of a recall budget kept for document passages whenever one is relevant
DOC_MIN_PASSAGE = 200  # characters: a passage cut shorter than this to fit the budget is dropped instead


def _fit_passage(doc: dict[str, Any], room: int) -> dict[str, Any] | None:
    """The hit with its passage cut to fit `room` tokens (`clipped`), or None if not even DOC_MIN_PASSAGE fits."""
    text = doc["text"]
    while len(text) > DOC_MIN_PASSAGE:
        text = text[: max(DOC_MIN_PASSAGE, int(len(text) * 0.8))]
        cut = {**doc, "text": text.rstrip() + " …", "clipped": True}
        if _estimate_tokens(cut) <= room:
            return cut
    return None


def _fts_fallback_query(text: str, *, operator: str = " ") -> str:
    tokens = [tok for tok in text.split() if re.search(r"[^\W_]", tok, re.UNICODE)]
    return operator.join('"' + tok.replace('"', '""') + '"' for tok in tokens)


def _run_fts(
    conn: sqlite3.Connection,
    sql: str,
    query_text: str,
    params_after: tuple[Any, ...] = (),
) -> list[sqlite3.Row]:
    try:
        return conn.execute(sql, (query_text, *params_after)).fetchall()
    except sqlite3.OperationalError:
        fb = _fts_fallback_query(query_text)
        if not fb:
            return []
        try:
            return conn.execute(sql, (fb, *params_after)).fetchall()
        except sqlite3.OperationalError:
            return []


def _doc_link(path: str) -> str | None:
    try:
        return signing.document_link(path)
    except ValueError:
        return None


def _document_hits(
    vc: sqlite3.Connection, q_vec: bytes | None, k: int, query_text: str = ""
) -> list[dict[str, Any]]:
    """Best document passages for a query (vector KNN + FTS5), at most one per document, with a download link."""
    if vc.execute("SELECT 1 FROM sqlite_master WHERE name = 'doc_chunks'").fetchone() is None:
        return []
    cap = max(2, k // 2)
    rows = [((r["path"], r["chunk"]), r["embedding"])
            for r in vc.execute("SELECT path, chunk, embedding FROM doc_chunks").fetchall()]
    hits: list[dict[str, Any]] = []
    seen: set[str] = set()
    for (path, chunk), sim in embed.nearest_int8(q_vec, rows, max(24, 8 * k)):
        if sim < DOC_MIN_SIMILARITY or path in seen:
            continue
        seen.add(path)
        meta = vc.execute("SELECT name, mime FROM documents WHERE path = ?", (path,)).fetchone()
        text = vc.execute("SELECT text FROM doc_chunks WHERE path = ? AND chunk = ?", (path, chunk)).fetchone()
        hits.append({"path": path, "name": meta["name"] if meta else path, "mime": meta["mime"] if meta else None,
                     "chunk": chunk, "score": round(sim, 4), "text": text["text"] if text else "",
                     "url": _doc_link(path)})
        if len(hits) >= cap:
            return hits

    if query_text.strip() and vc.execute("SELECT 1 FROM sqlite_master WHERE name = 'doc_chunks_fts'").fetchone():
        fts_rows = _run_fts(
            vc,
            """
            SELECT c.path, c.chunk, c.text, d.name, d.mime, bm25(doc_chunks_fts) AS rank
            FROM doc_chunks_fts
            JOIN doc_chunks c ON c.rowid = doc_chunks_fts.rowid
            JOIN documents d ON d.path = c.path
            WHERE doc_chunks_fts MATCH ?
            ORDER BY rank, c.path ASC, c.chunk ASC
            LIMIT ?
            """,
            query_text,
            (max(6, 2 * k),),
        )
        for r in fts_rows:
            path = r["path"]
            if path in seen:
                continue
            seen.add(path)
            hits.append({
                "path": path,
                "name": r["name"],
                "mime": r["mime"],
                "chunk": r["chunk"],
                "score": round(-float(r["rank"]), 4),
                "via": "fts",
                "text": r["text"],
                "url": _doc_link(path),
            })
            if len(hits) >= cap:
                break
    return hits


def search(
    db_path: Path | str | None,
    query_text: str,
    *,
    scope: str = "all",
    limit: int = 15,
    vec_db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Full-text search (SQLite FTS5 + BM25 snippets) across episodes, items, and documents."""
    if not query_text or not query_text.strip():
        raise ValueError("query must not be empty")
    if scope not in ("all", "episodes", "items", "documents"):
        raise ValueError("scope must be one of: all, episodes, items, documents")
    lim = max(1, min(int(limit), 50))
    target = Path(db_path) if db_path is not None else config.DB_PATH
    vpath = config.vec_db_path(db_path) if vec_db_path is None else Path(vec_db_path)

    episodes_hits: list[dict[str, Any]] = []
    items_hits: list[dict[str, Any]] = []
    doc_hits: list[dict[str, Any]] = []

    with contextlib.closing(connect(target)) as conn:
        if scope in ("all", "episodes"):
            rows = _run_fts(
                conn,
                """
                SELECT e.id, e.at, e.kind, e.source, e.actor, e.trust, e.context,
                       snippet(episodes_fts, -1, '«', '»', '…', 24) AS snippet,
                       bm25(episodes_fts) AS rank,
                       (SELECT group_concat(item_id, ',') FROM episode_items WHERE episode_id = e.id) AS items
                FROM episodes_fts
                JOIN episodes e ON e.id = episodes_fts.rowid
                WHERE episodes_fts MATCH ? AND e.kind <> 'sleep'
                ORDER BY rank, e.id DESC
                LIMIT ?
                """,
                query_text,
                (lim,),
            )
            episodes_hits = [
                {
                    "id": int(r["id"]),
                    "at": r["at"],
                    "kind": r["kind"],
                    "source": r["source"],
                    "actor": r["actor"],
                    "trust": r["trust"],
                    "context": r["context"],
                    "snippet": r["snippet"],
                    "items": r["items"].split(",") if r["items"] else [],
                }
                for r in rows
            ]

        if scope in ("all", "items"):
            unfolded = {
                r["item_id"]: int(r["newer_episodes"])
                for r in conn.execute("SELECT item_id, newer_episodes FROM v_unfolded").fetchall()
            }
            rows = _run_fts(
                conn,
                """
                SELECT i.id, i.kind, i.title, i.status,
                       snippet(items_fts, -1, '«', '»', '…', 24) AS snippet,
                       bm25(items_fts) AS rank
                FROM items_fts
                JOIN items i ON i.rowid = items_fts.rowid
                WHERE items_fts MATCH ? AND i.status = 'active'
                ORDER BY rank, i.id ASC
                LIMIT ?
                """,
                query_text,
                (lim,),
            )
            for r in rows:
                entry: dict[str, Any] = {
                    "id": r["id"],
                    "kind": r["kind"],
                    "title": r["title"],
                    "status": r["status"],
                    "snippet": r["snippet"],
                }
                if unfolded.get(r["id"]):
                    entry["newer_episodes"] = unfolded[r["id"]]
                items_hits.append(entry)

    if scope in ("all", "documents") and vpath.exists():
        with contextlib.closing(sqlite3.connect(str(vpath), timeout=5.0, isolation_level=None)) as vc:
            vc.row_factory = sqlite3.Row
            if vc.execute("SELECT 1 FROM sqlite_master WHERE name = 'doc_chunks_fts'").fetchone():
                rows = _run_fts(
                    vc,
                    """
                    SELECT c.path, c.chunk, d.name, d.mime,
                           snippet(doc_chunks_fts, -1, '«', '»', '…', 24) AS snippet,
                           bm25(doc_chunks_fts) AS rank
                    FROM doc_chunks_fts
                    JOIN doc_chunks c ON c.rowid = doc_chunks_fts.rowid
                    JOIN documents d ON d.path = c.path
                    WHERE doc_chunks_fts MATCH ?
                    ORDER BY rank, c.path ASC, c.chunk ASC
                    LIMIT ?
                    """,
                    query_text,
                    (lim,),
                )
                doc_hits = [
                    {
                        "path": r["path"],
                        "chunk": int(r["chunk"]),
                        "name": r["name"],
                        "mime": r["mime"],
                        "snippet": r["snippet"],
                        "url": _doc_link(r["path"]),
                    }
                    for r in rows
                ]

    return {
        "query": query_text,
        "scope": scope,
        "episodes": episodes_hits,
        "items": items_hits,
        "documents": doc_hits,
    }


def recall(
    db_path: Path | str | None,
    query_text: str,
    budget: int = 1800,
    k: int = 6,
    *,
    vec_db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Hybrid int8 retrieval across items_vec + episodes_vec, exact/LIKE fallback, and 1-hop attach."""
    if not query_text or not query_text.strip():
        raise ValueError("query must not be empty")
    budget = max(200, int(budget))
    k = max(1, min(int(k), 25))
    target = Path(db_path) if db_path is not None else config.DB_PATH
    vpath = config.vec_db_path(db_path) if vec_db_path is None else Path(vec_db_path)

    q_vec = embed.query(query_text)
    terms = set(re.findall(r"[a-z0-9]+", query_text.lower()))
    opaque = _opaque_tokens(query_text)

    with contextlib.closing(connect(target)) as conn:
        active_rows = conn.execute(
            "SELECT id, kind, title, body FROM items WHERE status = 'active'"
        ).fetchall()

        if vpath.exists():
            with contextlib.closing(sqlite3.connect(str(vpath), timeout=5.0, isolation_level=None)) as vc:
                vc.row_factory = sqlite3.Row
                item_vec_rows = [
                    (r["item_id"], r["embedding"])
                    for r in vc.execute("SELECT item_id, embedding FROM items_vec").fetchall()
                ]
                ep_vec_rows = [
                    (r["episode_id"], r["embedding"])
                    for r in vc.execute("SELECT episode_id, embedding FROM episodes_vec").fetchall()
                ]
                doc_hits = _document_hits(vc, q_vec, k, query_text=query_text)
        else:
            item_vec_rows = []
            ep_vec_rows = []
            doc_hits = []

        item_vec_scores = dict(embed.nearest_int8(q_vec, item_vec_rows, len(item_vec_rows)))
        ep_vec_hits = [
            (int(eid), sim)
            for eid, sim in embed.nearest_int8(q_vec, ep_vec_rows, max(4, k))
            if sim >= 0.45
        ]
        item_fts_hits = {
            r["id"]
            for r in _run_fts(
                conn,
                """
                SELECT i.id FROM items_fts
                JOIN items i ON i.rowid = items_fts.rowid
                WHERE items_fts MATCH ? AND i.status = 'active'
                ORDER BY bm25(items_fts)
                LIMIT ?
                """,
                query_text,
                (max(6, k),),
            )
        }
        ep_fts_hits = [
            int(r["id"])
            for r in _run_fts(
                conn,
                """
                SELECT e.id FROM episodes_fts
                JOIN episodes e ON e.id = episodes_fts.rowid
                WHERE episodes_fts MATCH ? AND e.kind <> 'sleep'
                ORDER BY bm25(episodes_fts)
                LIMIT ?
                """,
                query_text,
                (max(6, k),),
            )
        ]

        item_like_hits: set[str] = set()
        ep_like_hits: list[int] = []
        for tok in opaque:
            pat = _like_pattern(tok)
            for r in conn.execute(
                """
                SELECT id FROM items
                WHERE status = 'active' AND (body LIKE ? ESCAPE '\\' OR title LIKE ? ESCAPE '\\')
                """,
                (pat, pat),
            ).fetchall():
                item_like_hits.add(r["id"])
            for r in conn.execute(
                """
                SELECT id FROM episodes
                WHERE context LIKE ? ESCAPE '\\' OR detail LIKE ? ESCAPE '\\'
                ORDER BY id DESC LIMIT 6
                """,
                (pat, pat),
            ).fetchall():
                eid = int(r["id"])
                if eid not in ep_like_hits:
                    ep_like_hits.append(eid)

        item_meta: dict[str, dict[str, Any]] = {}
        ranked: list[tuple[float, str, dict[str, float]]] = []
        for r in active_rows:
            item_id = r["id"]
            item_meta[item_id] = {
                "id": item_id,
                "kind": r["kind"],
                "title": r["title"],
                "body": r["body"],
            }
            v_sim = round(max(0.0, item_vec_scores.get(item_id, 0.0)) * 1.65, 4)
            slug_tokens = set(re.findall(r"[a-z0-9]+", item_id.lower())) | set(
                re.findall(r"[a-z0-9]+", r["title"].lower())
            )
            exact = 0.65 if terms & slug_tokens else 0.0
            fts_boost = 0.8 if item_id in item_fts_hits else 0.0
            opaque_boost = 2.0 if item_id in item_like_hits else 0.0
            total = round(v_sim + exact + fts_boost + opaque_boost, 4)
            ranked.append((total, item_id, {
                "vec": v_sim, "exact": exact, "fts": fts_boost, "opaque": opaque_boost, "total": total,
            }))

        ranked.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
        top_items_full: list[dict[str, Any]] = [
            {**item_meta[item_id], "score": score}
            for total, item_id, score in ranked[:k]
            if total > 0.0
        ]
        top_set = {it["id"] for it in top_items_full}

        direct_ep_ids: list[int] = list(ep_like_hits)
        for eid in ep_fts_hits:
            if eid not in direct_ep_ids:
                direct_ep_ids.append(eid)
        for eid, _ in ep_vec_hits:
            if eid not in direct_ep_ids:
                direct_ep_ids.append(eid)

        if direct_ep_ids:
            ph = ",".join("?" for _ in direct_ep_ids)
            for b in conn.execute(
                f"SELECT DISTINCT item_id FROM episode_items WHERE episode_id IN ({ph})",
                tuple(direct_ep_ids),
            ).fetchall():
                iid = b["item_id"]
                if iid in item_meta and iid not in top_set:
                    top_set.add(iid)
                    top_items_full.append(
                        {
                            **item_meta[iid],
                            "via": "episodes_vec",
                            "score": {"vec": 0.0, "exact": 0.0, "opaque": 0.0, "total": 0.5},
                        }
                    )

        attached_links: list[dict[str, Any]] = []
        attached_ids: set[str] = set()
        if top_set:
            ph_ids = ",".join("?" for _ in top_set)
            ph_rels = ",".join("?" for _ in _ATTACH_RELS)
            for link in conn.execute(
                f"""
                SELECT src, rel, dst, weight
                FROM links
                WHERE status = 'active'
                  AND rel IN ({ph_rels})
                  AND (src IN ({ph_ids}) OR dst IN ({ph_ids}))
                ORDER BY weight DESC, src ASC, dst ASC
                LIMIT 12
                """,
                (*_ATTACH_RELS, *tuple(top_set), *tuple(top_set)),
            ).fetchall():
                attached_links.append(
                    {"src": link["src"], "rel": link["rel"], "dst": link["dst"], "weight": float(link["weight"])}
                )
                attached_ids.update((link["src"], link["dst"]))

        neighbor_ids = sorted(iid for iid in attached_ids if iid in item_meta and iid not in top_set)
        attached_items_full = [item_meta[iid] for iid in neighbor_ids]

        # Loops that are due, and open loops on anything the query brought up.
        loop_cols = "id, kind, text, item_id, counterparty, due_at, remind_at, overdue"
        open_loops = {int(r["id"]): dict(r) for r in conn.execute(f"SELECT {loop_cols} FROM v_wake_loops").fetchall()}
        loop_targets = top_set | set(neighbor_ids)
        if loop_targets:
            ph_loop = ",".join("?" for _ in loop_targets)
            for r in conn.execute(
                f"SELECT {loop_cols} FROM v_open_loops WHERE item_id IN ({ph_loop}) OR counterparty_id IN ({ph_loop})",
                (*tuple(loop_targets), *tuple(loop_targets)),
            ).fetchall():
                open_loops.setdefault(int(r["id"]), dict(r))
        unfolded = {r["item_id"]: int(r["newer_episodes"]) for r in conn.execute(
            "SELECT item_id, newer_episodes FROM v_unfolded").fetchall()}
        for it in top_items_full:
            if unfolded.get(it["id"]):
                it["newer_episodes"] = unfolded[it["id"]]  # the page is older than the ledger: read lens(id)

        episodes_by_id: dict[int, dict[str, Any]] = {}
        ordered_ep_ids: list[int] = []
        if direct_ep_ids:
            ph_ep = ",".join("?" for _ in direct_ep_ids)
            by_id = {
                int(r["id"]): dict(r)
                for r in conn.execute(
                    f"""
                    SELECT id, at, kind, source, context, detail, confidence, uri
                    FROM episodes WHERE id IN ({ph_ep})
                    """,
                    tuple(direct_ep_ids),
                ).fetchall()
            }
            for eid in direct_ep_ids:
                if eid in by_id:
                    episodes_by_id[eid] = by_id[eid]
                    ordered_ep_ids.append(eid)

        if top_set:
            ph_top = ",".join("?" for _ in top_set)
            for r in conn.execute(
                f"""
                SELECT DISTINCT e.id, e.at, e.kind, e.source, e.context, e.detail, e.confidence, e.uri
                FROM episodes e
                JOIN episode_items ei ON ei.episode_id = e.id
                WHERE ei.item_id IN ({ph_top})
                ORDER BY e.at DESC, e.id DESC
                LIMIT ?
                """,
                (*tuple(top_set), max(3, k)),
            ).fetchall():
                eid = int(r["id"])
                if eid not in episodes_by_id:
                    episodes_by_id[eid] = dict(r)
                    ordered_ep_ids.append(eid)

        episodes_full = [episodes_by_id[eid] for eid in ordered_ep_ids]

    packet: dict[str, Any] = {
        "query": query_text,
        "open_loops": list(open_loops.values()),
        "attached_links": attached_links,
        "items": [],
        "attached_items": [],
        "episodes": [],
        "documents": [],
    }
    used = _estimate_tokens(packet)
    # Documents are filled last, so long item bodies used to crowd out every passage. When a passage clears
    # DOC_MIN_SIMILARITY, items, attached items and episodes leave DOC_BUDGET_SHARE of the budget to documents.
    own = budget - int(budget * DOC_BUDGET_SHARE) if doc_hits else budget
    for item in top_items_full:
        cost = _estimate_tokens(item)
        if used + cost <= own or not packet["items"]:
            packet["items"].append(item)
            used += cost
    for item in attached_items_full:
        cost = _estimate_tokens(item)
        if used + cost <= own:
            packet["attached_items"].append(item)
            used += cost
    for ep in episodes_full:
        cost = _estimate_tokens(ep)
        if used + cost <= own:
            packet["episodes"].append(ep)
            used += cost
    for doc in doc_hits:
        cost = _estimate_tokens(doc)
        if used + cost > budget:  # a long first item can take the reserve; a shorter passage still points the way
            doc = _fit_passage(doc, budget - used)
            if doc is None:
                continue
            cost = _estimate_tokens(doc)
        packet["documents"].append(doc)
        used += cost
    packet["approx_tokens"] = used
    return packet


# ---- Ledger: observe, lens, wake, tx ----

# Trust has four levels, from strongest to weakest:
#   user       Andrii's own words and channels (typed notes, calendar, mail sent from one of his addresses)
#   known      an address in `identities`, or an authenticated message from an institutional domain
#   agent      an episode an agent wrote on his behalf: a summary, a claim, a session note, a heartbeat result
#   unverified cold inbound mail, bulk senders, groups, and anything else
TRUST_LEVELS = ("user", "known", "agent", "unverified")

# Sources that are Andrii himself. `email` is not here: his Sent mail becomes `user` through the address in
# `identities`, so inbound mail from a stranger never does.
USER_SOURCES = frozenset({"user", "calendar"})

# Episodes an agent wrote. `assistant` and `session` are the notes his coding agents keep; `collaborator` and
# `heartbeat` are the always-on agents; `tutor` is the teaching agent; `web` is a clipping.
AGENT_SOURCES = frozenset({"assistant", "collaborator", "heartbeat", "tutor", "session", "web"})

# Where the ingest's authentication result lives. `auth` holds the message's Authentication-Results summary, such
# as 'dkim=pass dmarc=pass'. Only an aligned DMARC pass can make an institutional domain `known`: a DKIM pass for
# the sending ESP (the Nova Post case, d=esputnik.com with dmarc=fail for novapost.com) is not enough.
_AUTH_PASS_MARKERS = ("dmarc=pass",)
NOW_SQL = "strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_PHONE_RE = re.compile(r"(?:phone|mobile|whatsapp|tel)[^\n]{0,40}?(\+?\d[\d\s().\-]{7,}\d)", re.IGNORECASE)
_PHONE_LIKE_RE = re.compile(r"^[+()\d][\d\s().\-]{6,}$")


def _normalize_address(address: str | None) -> str | None:
    if address is None:
        return None
    value = address.strip().lower()
    if not value:
        return None
    # A phone or chat id may arrive spaced ('+20 10 01092596'); identities store it compact. Without this, an
    # ingest that passes the raw WhatsApp key never matches the identity row.
    if "@" not in value and _PHONE_LIKE_RE.match(value):
        compact = re.sub(r"[^\d+]", "", value)
        if len(re.sub(r"\D", "", compact)) >= 8:
            return compact
    return value


def _auth_passed(auth: str | None) -> bool:
    """True only for a `dmarc=pass` token, never for a bare address or a From header.

    The ingest is trusted to put the aligned DMARC result for the From domain in `auth`; this function does not
    parse `header.from` or recompute alignment. A DKIM pass for another domain (the Nova Post case) is not enough.
    """
    if not auth:
        return False
    value = auth.strip().lower()
    return any(marker in value for marker in _AUTH_PASS_MARKERS)


def identity_config(path: Path | str | None = None) -> dict[str, Any]:
    """The reviewed identity seed: Andrii's own addresses and the institutional domains he accepts.

    Lives in `$VAULT_ROOT/usr/identities.json` so his addresses are not in this repository. A missing or broken
    file means no seeded addresses and no institutional domains, which fails safe: everything stays `unverified`.
    """
    target = Path(path) if path is not None else config.VAULT_ROOT / "usr" / "identities.json"
    empty: dict[str, Any] = {"own_addresses": [], "institutional_domains": []}
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return empty
    if not isinstance(raw, dict):
        return empty
    own = [a for a in (_normalize_address(x) for x in raw.get("own_addresses", []) if isinstance(x, str)) if a]
    domains = []
    for value in raw.get("institutional_domains", []):
        if isinstance(value, str) and value.strip():
            domains.append(value.strip().lower().lstrip("@."))
    return {"own_addresses": own, "institutional_domains": domains}


def _institutional_domain(address: str, domains: list[str] | tuple[str, ...] | set[str]) -> bool:
    domain = address.rsplit("@", 1)[-1] if "@" in address else ""
    return any(domain == d or domain.endswith("." + d) for d in domains)


def _stamp_trust(
    conn: sqlite3.Connection,
    source: str,
    address: str | None,
    *,
    auth: str | None = None,
    sent: bool = False,
    identity_config_data: dict[str, Any] | None = None,
) -> str:
    """How far a source can be trusted. Decided here from who sent it, never by the writer.

    An agent's episode is `agent` whatever it carries. His own address is `user` only when the episode is his
    own words (`source` user/calendar), came from a Sent folder (`sent`), or the message passes DMARC: a
    spoofed From header alone is not enough. Any other address is `known` only from its `identities` row, or, for
    an institutional domain, from a `dmarc=pass` result.
    """
    if source in AGENT_SOURCES:
        return "agent"
    normalized = _normalize_address(address)
    if normalized is not None:
        cfg = identity_config_data if identity_config_data is not None else identity_config()
        row = conn.execute("SELECT trust FROM identities WHERE address = ?", (normalized,)).fetchone()
        if row is not None:
            if row["trust"] == "user":
                return "user" if (sent or source in USER_SOURCES or _auth_passed(auth)) else "unverified"
            return row["trust"]
        if _auth_passed(auth) and _institutional_domain(normalized, cfg["institutional_domains"]):
            return "known"
        return "unverified"
    return "user" if source in USER_SOURCES else "unverified"


def observe(
    db_path: Path | str | None,
    detail: str,
    *,
    context: str = "",
    source: str = "assistant",
    kind: str = "note",
    actor: str | None = None,
    address: str | None = None,
    auth: str | None = None,
    sent: bool = False,
    items: list[str] | dict[str, str] | None = None,
    at: str | None = None,
    uri: str | None = None,
    confidence: str | None = None,
    vec_db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Append one episode to the ledger, bound to its items, in one transaction. Trust is stamped from the sender.

    `address` is the sender's email address, phone number or chat id when the episode came from outside. When the
    local part was never observable but the message authenticates for an institutional domain, pass `@domain`
    (for example '@tum.de') rather than guessing a person's mailbox. `auth` is the message's
    Authentication-Results summary (for example 'dkim=pass dmarc=pass'); it is required for an institutional
    domain to reach `known` without a prior exchange. `sent` is true only when the episode came from the account's
    Sent folder; a From header alone never makes an own address `user`.
    """
    if not detail or not detail.strip():
        raise ValueError("detail must not be empty")
    target = Path(db_path) if db_path is not None else config.DB_PATH
    roles = items if isinstance(items, dict) else {i: "about" for i in (items or [])}
    normalized = _normalize_address(address)
    auth_value = auth.strip() if auth and auth.strip() else None
    with contextlib.closing(connect(target)) as conn:
        trust = _stamp_trust(conn, source, normalized, auth=auth_value, sent=sent)
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute(
                f"INSERT INTO episodes(at, kind, source, context, detail, confidence, uri, actor, address, auth, "
                f"sent, trust) VALUES (COALESCE(?, {NOW_SQL}), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (at, kind, source, context, detail, confidence, uri, actor, normalized, auth_value, int(sent),
                 trust),
            )
            episode_id = int(cur.lastrowid)
            unknown = []
            for item_id, role in roles.items():
                if conn.execute("SELECT 1 FROM items WHERE id = ?", (item_id,)).fetchone() is None:
                    unknown.append(item_id)
                    continue
                conn.execute(
                    "INSERT OR IGNORE INTO episode_items(episode_id, item_id, role) VALUES (?, ?, ?)",
                    (episode_id, item_id, role),
                )
            conn.execute("COMMIT")
        except Exception as err:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            if isinstance(err, sqlite3.Error):
                raise ValueError(f"SQL error: {err}") from None
            raise
    sync_vectors(target, vec_db_path=vec_db_path)
    out: dict[str, Any] = {
        "episode_id": episode_id,
        "trust": trust,
        "address": normalized,
        "auth": auth_value,
        "sent": bool(sent),
        "bound": [i for i in roles if i not in unknown],
    }
    if unknown:
        out["unknown_items"] = unknown
    return out


_NAME_STOPWORDS = frozenset({"the", "and", "von", "van", "der", "die", "das", "dr", "prof", "herr", "frau"})


def _person_addresses(item: sqlite3.Row) -> list[str]:
    """The addresses a person page itself carries, with a guard against picking up a third party's address.

    An email is accepted only when one of the person's name tokens appears in its local part. A phone is accepted
    only when the page labels it as a phone, mobile, WhatsApp or tel number. This is evidence from the page, not
    from the From header of a message.
    """
    tokens = [
        tok for tok in re.findall(r"[a-z0-9]+", (item["title"] or "").lower())
        if len(tok) >= 3 and tok not in _NAME_STOPWORDS
    ]
    body = item["body"] or ""
    found: list[str] = []
    for raw in _EMAIL_RE.findall(body):
        local = raw.lower().split("@", 1)[0]
        if any(tok in local for tok in tokens):
            found.append(raw.lower())
    for raw in _PHONE_RE.findall(body):
        digits = re.sub(r"[^\d+]", "", raw)
        if len(re.sub(r"\D", "", digits)) >= 8:
            found.append(digits)
    seen: set[str] = set()
    return [a for a in found if not (a in seen or seen.add(a))]


def seed_identities(
    db_path: Path | str | None,
    *,
    own_addresses: list[str] | None = None,
    dry_run: bool = True,
    include_item_addresses: bool = True,
) -> dict[str, Any]:
    """Seed `identities` from evidence already in the vault.

    (a) Andrii's own addresses, from `$VAULT_ROOT/usr/identities.json` (or the argument), as `user`.
    (b) Addresses carried by an active person item, as `known`, when the address matches the person's name.
    (c) A prior two-way exchange is not in the ledger yet; the ingest adds it with `record_exchange` on the first
        reply, so this function does not invent it.

    Idempotent. Never demotes an existing `user` row. `dry_run` reports what it would write and changes nothing.
    """
    cfg = identity_config()
    own = own_addresses if own_addresses is not None else cfg["own_addresses"]
    target = Path(db_path) if db_path is not None else config.DB_PATH
    proposed: list[dict[str, Any]] = []
    for raw in own:
        normalized = _normalize_address(raw)
        if normalized:
            proposed.append({"address": normalized, "item_id": None, "trust": "user",
                             "note": "Andrii's own address", "source": "own"})
    with contextlib.closing(connect(target)) as conn:
        if include_item_addresses:
            for item in conn.execute(
                "SELECT id, title, body FROM items WHERE kind = 'person' AND status = 'active' ORDER BY id"
            ).fetchall():
                for normalized in _person_addresses(item):
                    proposed.append({"address": normalized, "item_id": item["id"], "trust": "known",
                                     "note": f"address on person item {item['id']}", "source": "person_item"})
        # One row per address; an own address wins over a person-page hit.
        merged: dict[str, dict[str, Any]] = {}
        for row in proposed:
            current = merged.get(row["address"])
            if current is None or (row["source"] == "own" and current["source"] != "own"):
                merged[row["address"]] = row
        rows = list(merged.values())
        if not dry_run and rows:
            conn.execute("BEGIN IMMEDIATE")
            try:
                for row in rows:
                    if row["source"] == "own":
                        conn.execute(
                            "INSERT INTO identities(address, item_id, trust, note) VALUES (?, ?, 'user', ?) "
                            "ON CONFLICT(address) DO UPDATE SET trust = 'user', "
                            "item_id = COALESCE(identities.item_id, excluded.item_id), "
                            "note = CASE WHEN identities.note = '' THEN excluded.note ELSE identities.note END",
                            (row["address"], row["item_id"], row["note"]),
                        )
                    else:
                        conn.execute(
                            "INSERT INTO identities(address, item_id, trust, note) VALUES (?, ?, 'known', ?) "
                            "ON CONFLICT(address) DO UPDATE SET "
                            "trust = CASE WHEN identities.trust = 'user' THEN 'user' "
                            "WHEN identities.trust = 'unverified' THEN 'known' ELSE identities.trust END, "
                            "item_id = COALESCE(identities.item_id, excluded.item_id), "
                            "note = CASE WHEN identities.note = '' THEN excluded.note ELSE identities.note END",
                            (row["address"], row["item_id"], row["note"]),
                        )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
    return {"dry_run": dry_run, "counts": {"proposed": len(rows)}, "rows": rows}


def record_exchange(
    db_path: Path | str | None,
    address: str,
    *,
    item_id: str | None = None,
    note: str = "",
) -> dict[str, Any]:
    """Record the first two-way exchange with an address: inbound from them and outbound from Andrii.

    That is evidence a From header alone is not. The address becomes `known` (or stays `user` when it is one of
    Andrii's own), and later inbound episodes from it are stamped from this row. Idempotent; never demotes.
    """
    normalized = _normalize_address(address)
    if normalized is None:
        raise ValueError("address must not be blank")
    cfg = identity_config()
    is_own = normalized in cfg["own_addresses"]
    target = Path(db_path) if db_path is not None else config.DB_PATH
    with contextlib.closing(connect(target)) as conn:
        existing = conn.execute("SELECT * FROM identities WHERE address = ?", (normalized,)).fetchone()
        conn.execute("BEGIN IMMEDIATE")
        try:
            if existing is None:
                trust = "user" if is_own else "known"
                conn.execute(
                    "INSERT INTO identities(address, item_id, trust, note) VALUES (?, ?, ?, ?)",
                    (normalized, item_id, trust, note),
                )
                created = True
            else:
                if is_own:
                    trust = "user"
                elif existing["trust"] == "unverified":
                    trust = "known"
                else:
                    trust = existing["trust"]
                conn.execute(
                    "UPDATE identities SET trust = ?, item_id = COALESCE(?, item_id), "
                    "note = CASE WHEN ? <> '' THEN ? ELSE note END WHERE address = ?",
                    (trust, item_id, note, note, normalized),
                )
                created = False
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        for_id = item_id if item_id is not None else (existing["item_id"] if existing is not None else None)
    return {"address": normalized, "trust": trust, "created": created, "item_id": for_id}


def restamp_trust(
    db_path: Path | str | None,
    *,
    since: str | None = None,
    senders: dict[int | str, str] | None = None,
    auth: dict[int | str, str | None] | None = None,
    sent: dict[int | str, bool] | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Re-derive `trust` for existing episodes from a reviewed sender map.

    Episodes written before the address was kept cannot re-derive their own sender. `senders` maps episode id to
    address, `auth` to its authentication result and `sent` to whether it came from a Sent folder; all come from a
    reviewed file, never from the From header alone. A foreign episode with no address in the row and none in the
    map is left alone: the re-stamp never demotes what it cannot reclassify. Agent and own-channel episodes are
    source-derived and need no map. `dry_run` reports the changes and writes nothing.
    """
    sender_map = {int(k): _normalize_address(v) for k, v in (senders or {}).items()}
    auth_map = {int(k): v for k, v in (auth or {}).items()}
    sent_map = {int(k): bool(v) for k, v in (sent or {}).items()}
    cfg = identity_config()
    target = Path(db_path) if db_path is not None else config.DB_PATH
    where = "WHERE at >= ?" if since else ""
    params: tuple = (since,) if since else ()
    with contextlib.closing(connect(target)) as conn:
        rows = conn.execute(
            f"SELECT id, at, source, actor, address, auth, sent, trust FROM episodes {where} ORDER BY id", params
        ).fetchall()
        changes: list[dict[str, Any]] = []
        for row in rows:
            address = row["address"] or sender_map.get(int(row["id"]))
            if address is None and row["source"] not in AGENT_SOURCES and row["source"] not in USER_SOURCES:
                continue
            new_trust = _stamp_trust(
                conn, row["source"], address,
                auth=row["auth"] or auth_map.get(int(row["id"])),
                sent=bool(row["sent"]) or sent_map.get(int(row["id"]), False),
                identity_config_data=cfg,
            )
            if new_trust != row["trust"]:
                changes.append({
                    "id": int(row["id"]), "source": row["source"], "actor": row["actor"], "address": address,
                    "from": row["trust"], "to": new_trust,
                })
        if not dry_run and changes:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.executemany("UPDATE episodes SET trust = ? WHERE id = ?",
                                 [(c["to"], c["id"]) for c in changes])
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
    counts: dict[str, int] = {}
    for change in changes:
        key = f"{change['from']}->{change['to']}"
        counts[key] = counts.get(key, 0) + 1
    return {"dry_run": dry_run, "since": since, "examined": len(rows), "changed": len(changes),
            "counts": counts, "changes": changes}


def _loops(conn: sqlite3.Connection, where: str, params: tuple = ()) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(f"SELECT * FROM v_open_loops WHERE {where}", params).fetchall()]


def lens(
    db_path: Path | str | None,
    item_id: str,
    episodes: int = 50,
    *,
    include_related: bool = True,
) -> dict[str, Any]:
    """An item as it stands now: its page together with everything recorded since the page was written.

    Episodes newer than the page come first and override it where they differ, except that an `unverified`
    episode never overrides something the page, Andrii or a known contact established.
    """
    target = Path(db_path) if db_path is not None else config.DB_PATH
    with contextlib.closing(connect(target)) as conn:
        it = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
        if it is None:
            raise ValueError(f"no item {item_id!r}")
        ep_cols = "e.id, e.at, e.kind, e.source, e.actor, e.trust, e.context, e.detail, e.uri"
        newer = [dict(r) for r in conn.execute(
            f"SELECT {ep_cols} FROM episodes e JOIN episode_items ei ON ei.episode_id = e.id "
            "WHERE ei.item_id = ? AND e.id > ? AND e.kind <> 'sleep' GROUP BY e.id ORDER BY e.id",
            (item_id, it["compiled_through"])).fetchall()]
        earlier = [dict(r) for r in conn.execute(
            f"SELECT {ep_cols} FROM episodes e JOIN episode_items ei ON ei.episode_id = e.id "
            "WHERE ei.item_id = ? AND e.id <= ? AND e.kind <> 'sleep' GROUP BY e.id ORDER BY e.id DESC LIMIT ?",
            (item_id, it["compiled_through"], max(0, int(episodes)))).fetchall()]
        earlier_total = int(conn.execute(
            "SELECT count(DISTINCT e.id) FROM episodes e JOIN episode_items ei ON ei.episode_id = e.id "
            "WHERE ei.item_id = ? AND e.id <= ? AND e.kind <> 'sleep'",
            (item_id, it["compiled_through"])).fetchone()[0])
        links = [dict(r) for r in conn.execute(
            "SELECT src, rel, dst, weight, note FROM links WHERE status = 'active' AND (src = ? OR dst = ?) "
            "ORDER BY rel, src, dst", (item_id, item_id)).fetchall()]
        loops = _loops(conn, "item_id = ? OR counterparty_id = ?", (item_id, item_id))
        revisions = int(conn.execute("SELECT count(*) FROM item_revisions WHERE item_id = ?", (item_id,)).fetchone()[0])
        related: list[dict[str, Any]] = []
        if include_related:
            title_tokens = [
                tok for tok in re.findall(r"[^\W_]+", it["title"], re.UNICODE) if len(tok) >= 2
            ][:8]
            if title_tokens:
                match_expr = " OR ".join('"' + t.replace('"', '""') + '"' for t in title_tokens)
                related = [dict(r) for r in _run_fts(
                    conn,
                    f"SELECT {ep_cols} FROM episodes_fts "
                    "JOIN episodes e ON e.id = episodes_fts.rowid "
                    "WHERE episodes_fts MATCH ? AND e.kind <> 'sleep' "
                    "AND NOT EXISTS (SELECT 1 FROM episode_items ei WHERE ei.episode_id = e.id AND ei.item_id = ?) "
                    "ORDER BY bm25(episodes_fts), e.id DESC LIMIT 5",
                    match_expr,
                    (item_id,),
                )]
    unverified = sum(1 for e in newer if e["trust"] == "unverified")
    if newer:
        note = (f"{len(newer)} episode(s) are newer than the page and are listed first; they override the page where "
                "they differ.")
        if unverified:
            note += (f" {unverified} of them are unverified: they do not override an established value until "
                     "Andrii confirms.")
    else:
        note = "The page is current with every episode bound to this item."
    return {
        "id": it["id"], "kind": it["kind"], "title": it["title"], "status": it["status"], "note": note,
        "newer_episodes": newer, "open_loops": loops, "page": it["body"], "props": json.loads(it["props"]),
        "page_updated_at": it["updated_at"], "page_compiled_through": it["compiled_through"],
        "earlier_versions": revisions, "links": links, "earlier_episodes": earlier,
        "earlier_episodes_total": earlier_total, "possibly_related": related,
    }


def wake(db_path: Path | str | None, *, advance: bool = False) -> dict[str, Any]:
    """What the always-on agent should look at now. `pending` is false when nothing arrived, nothing is due and
    nothing was approved.

    With `advance`, the cursor moves past the episodes returned, the due loops are marked as raised and approved
    proposals become `executing`, so the next call does not return them again.
    """
    target = Path(db_path) if db_path is not None else config.DB_PATH
    with contextlib.closing(connect(target)) as conn:
        new = [dict(r) for r in conn.execute("SELECT * FROM v_wake_episodes LIMIT 200").fetchall()]
        due = [dict(r) for r in conn.execute("SELECT * FROM v_wake_loops").fetchall()]
        approved = [dict(r) for r in conn.execute(
            "SELECT * FROM proposals WHERE status = 'approved' ORDER BY id").fetchall()]
        out: dict[str, Any] = {"pending": bool(new or due or approved), "new_episodes": new, "due_loops": due,
                               "approved_proposals": approved}
        if not advance or not out["pending"]:
            out["counts"] = {"new_episodes": len(new), "due_loops": len(due), "approved_proposals": len(approved)}
            if not out["pending"]:
                return out
        notes = conn.execute("SELECT body, updated_at FROM agent_notes WHERE name = 'now'").fetchone()
        out["notes"] = notes["body"] if notes else ""
        out["notes_updated_at"] = notes["updated_at"] if notes else None
        out["standing_rules"] = _loops(conn, "kind = 'standing_rule'")
        out["open_loops_next_14_days"] = _loops(
            conn, "COALESCE(remind_at, due_at) <= strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '+14 days')")
        out["recently_told"] = [dict(r) for r in conn.execute(
            "SELECT at, title, body, loop_id FROM outbox WHERE at >= strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-3 days') "
            "ORDER BY id DESC LIMIT 15").fetchall()]
        out["awaiting_his_answer"] = [dict(r) for r in conn.execute(
            "SELECT id, title, summary, created_at FROM proposals WHERE status = 'proposed' ORDER BY id").fetchall()]
        out["now"] = conn.execute(f"SELECT {NOW_SQL}").fetchone()[0]
        if advance:
            conn.execute("BEGIN IMMEDIATE")
            if new:
                conn.execute(
                    f"INSERT INTO cursors(name, pos, updated_at) VALUES ('wake:episode', ?, {NOW_SQL}) "
                    "ON CONFLICT(name) DO UPDATE SET pos = excluded.pos, updated_at = excluded.updated_at",
                    (str(new[-1]["id"]),))
            for loop in due:
                conn.execute(
                    f"UPDATE loops SET last_raised_at = {NOW_SQL}, raise_count = raise_count + 1 WHERE id = ?",
                    (loop["id"],))
            for prop in approved:
                conn.execute("UPDATE proposals SET status = 'executing' WHERE id = ?", (prop["id"],))
            conn.execute("COMMIT")
    return out


def run_tx(
    db_path: Path | str | None,
    statements: list[dict[str, Any] | str],
    *,
    vec_db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Run several SQL statements as one transaction: all of them apply, or none.

    Each statement is a string or `{"query": ..., "params": [...]}`. A parameter written as `"$N.col"` takes column
    `col` of the first row returned by statement N (0-based), so a later statement can use an id from an earlier one.
    """
    if not statements:
        raise ValueError("no statements")
    if len(statements) > 50:
        raise ValueError("at most 50 statements per transaction")
    target = Path(db_path) if db_path is not None else config.DB_PATH
    vpath = config.vec_db_path(db_path) if vec_db_path is None else Path(vec_db_path)
    results: list[dict[str, Any]] = []
    ref = re.compile(r"^\$(\d+)\.(\w+)$")

    def resolve(value: Any) -> Any:
        m = ref.match(value) if isinstance(value, str) else None
        if not m:
            return value
        n, col = int(m.group(1)), m.group(2)
        if n >= len(results) or not results[n]["rows"] or col not in results[n]["rows"][0]:
            raise ValueError(f"{value}: statement {n} returned no column {col!r}")
        return results[n]["rows"][0][col]

    with contextlib.closing(connect(target, vec_db_path=vpath, attach_vectors=True)) as conn:
        before = conn.total_changes
        deadline = time.monotonic() + config.SQL_TIMEOUT_SECONDS * 3
        conn.execute("BEGIN IMMEDIATE")
        conn.set_authorizer(_authorizer)
        conn.set_progress_handler(lambda: time.monotonic() > deadline, 10_000)
        try:
            for n, st in enumerate(statements):
                query, params = (st, None) if isinstance(st, str) else (st.get("query"), st.get("params"))
                if not query or re.match(r"\s*(begin|commit|rollback|savepoint|release)\b", query, re.I):
                    raise ValueError(f"statement {n}: transaction control is not allowed inside tx")
                if isinstance(params, dict):
                    params = {k: resolve(v) for k, v in params.items()}
                elif params is not None:
                    params = [resolve(v) for v in params]
                try:
                    cur = conn.execute(query, params if params is not None else [])
                except sqlite3.Error as err:
                    raise ValueError(f"statement {n}: {err}") from None
                if cur.description is None:
                    results.append({"rows": [], "rows_affected": max(cur.rowcount, 0)})
                else:
                    cols = [d[0] for d in cur.description]
                    rows = [{c: _clip_cell(v) for c, v in zip(cols, raw, strict=True)}
                            for raw in cur.fetchmany(ROW_LIMIT_MAX)]
                    results.append({"rows": rows, "rows_affected": max(cur.rowcount, 0)})
                cur.close()
            conn.set_authorizer(None)
            conn.set_progress_handler(None, 0)
            conn.execute("COMMIT")
        except Exception:
            conn.set_authorizer(None)
            conn.set_progress_handler(None, 0)
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        changed = conn.total_changes - before
        if vpath.exists():
            conn.execute("DETACH DATABASE vec")
    synced = sync_vectors(target, vec_db_path=vpath) if changed > 0 else 0
    return {"committed": True, "results": results, "vectors_synced": synced}
