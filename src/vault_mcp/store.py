"""SQLite store for Vault: two-DB split (vault.db + rebuildable int8 vectors.db)."""
from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import math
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


def schema_text(db_path: Path | str | None = None) -> str:
    """The tables as they are now (vault.db, then the documents index attached as `vec`)."""
    target = Path(db_path) if db_path is not None else config.DB_PATH
    with contextlib.closing(connect(target)) as conn:
        rows = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND sql IS NOT NULL "
            "AND name NOT LIKE 'sqlite_%' AND name NOT LIKE '%_fts_%' ORDER BY name"
        ).fetchall()
    parts = [r["sql"] + ";" for r in rows]
    parts.append("-- attached as `vec`:\n" + VEC_SCHEMA_PATH.read_text(encoding="utf-8"))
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


_STOPWORDS = frozenset(
    "a an and are as at be by did do does for from had has have how i in is it me my of on or our so that the "
    "their there this to was we were what when where which who why will with you your about did not".split()
)


def _fit_body(item: dict[str, Any], room: int) -> dict[str, Any]:
    """The item with its body cut to fit `room` tokens (`clipped`); read the rest with lens(id)."""
    body = item.get("body") or ""
    while body and _estimate_tokens({**item, "body": body}) > room and len(body) > DOC_MIN_PASSAGE:
        body = body[: max(DOC_MIN_PASSAGE, int(len(body) * 0.8))]
    if body == (item.get("body") or ""):
        return item
    return {**item, "body": body.rstrip() + " …", "clipped": True}


def _fts_fallback_query(text: str, *, operator: str = " ") -> str:
    tokens = [
        tok for tok in re.findall(r"[^\W_][\w.@+-]*", text, re.UNICODE)
        if tok.lower() not in _STOPWORDS and len(tok) >= 2
    ]
    return operator.join('"' + tok.replace('"', '""') + '"' for tok in tokens)


def _run_fts(
    conn: sqlite3.Connection,
    sql: str,
    query_text: str,
    params_after: tuple[Any, ...] = (),
) -> list[sqlite3.Row]:
    """The query as written; if that is not valid FTS5 or finds nothing, every word; then any word, best first."""
    try:
        rows = conn.execute(sql, (query_text, *params_after)).fetchall()
        if rows:
            return rows
    except sqlite3.OperationalError:
        pass
    for operator in (" ", " OR "):
        fb = _fts_fallback_query(query_text, operator=operator)
        if not fb or fb == query_text:
            continue
        try:
            rows = conn.execute(sql, (fb, *params_after)).fetchall()
        except sqlite3.OperationalError:
            continue
        if rows:
            return rows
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
        meta = vc.execute("SELECT name FROM documents WHERE path = ?", (path,)).fetchone()
        text = vc.execute("SELECT text FROM doc_chunks WHERE path = ? AND chunk = ?", (path, chunk)).fetchone()
        hits.append({"path": path, "name": meta["name"] if meta else path, "text": text["text"] if text else "",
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
            hits.append({"path": path, "name": r["name"], "text": r["text"], "url": _doc_link(path)})
            if len(hits) >= cap:
                break
    return hits


# ---- Supersession ----

_SUPERSESSION_STOPWORDS = frozenset(
    "a an and are as at be by did do does for from had has have how i in is it me my of on or our so that the "
    "their there this to was we were what when where which who why will with you your about not but they them "
    "then than into over after before during between out up down off again further once here all any both each "
    "few more most other some such no nor only own same too very can just should now also got get gets made make "
    "new old still one two three first last day days today time date episode episodes note notes andrii he his "
    "him she her we us i'm i've don't didn't it's".split()
)
_EXPLICIT_SUPERSESSION_PATTERNS = (
    re.compile(r"correction to episodes?\s+(\d+(?:\s*(?:,|and|&)\s*\d+)*)", re.I),
    re.compile(r"supersedes?\s+(?:episodes?\s+)?(\d+(?:\s*(?:,|and|&)\s*\d+)*)", re.I),
    re.compile(r"\bepisodes?\s+(\d+(?:\s*(?:,|and|&)\s*\d+)*)\s+(?:is|are)\s+superseded", re.I),
    re.compile(
        r"\bepisodes?\s+(\d+(?:\s*(?:,|and|&)\s*\d+)*)\s+(?:record|have|had|contain)"
        r"[^.\n]{0,120}\b(?:wrong|incorrect|corrected)",
        re.I,
    ),
)
_CORRECTION_START_RE = re.compile(r"^\s*(?:correction|corrected|revised)\b", re.I)
_CORRECTION_MENTION_RE = re.compile(r"\bcorrection to episodes?\b|\bsupersedes episodes?\b", re.I)
_OUTCOME_RE = re.compile(
    r"\balready rented out\b|\binzwischen vergeben\b|\bsuccessfully submitted\b|\bwill not be submitted\b|"
    r"\bdecided not to\b|\bAndrii dropped\b",
    re.I,
)
_STALE_STATE_RE = re.compile(
    r"\b(?:open question|opened|score|scores|enquir\w*|outreach|waiting|due|blocked|staged|prepared|proposal|"
    r"pending|overdue|requested|draft)\b",
    re.I,
)


def _supersession_tokens(text: str) -> set[str]:
    return {
        w for w in re.findall(r"[a-z0-9]+", (text or "").lower())
        if len(w) >= 3 and w not in _SUPERSESSION_STOPWORDS
    }


def _detect_supersessions(conn: sqlite3.Connection) -> dict[int, list[int]]:
    """Map a superseded episode id to later episodes that correct or supersede it.

    Signals: explicit references ("Correction to episode N", "supersedes episodes N, M") and later corrective or
    resolution episodes bound to the same item with strong token overlap.
    """
    rows = conn.execute("SELECT id, context, detail FROM episodes WHERE kind <> 'sleep' ORDER BY id").fetchall()
    if not rows:
        return {}
    ids = [int(r["id"]) for r in rows]
    context = {int(r["id"]): r["context"] or "" for r in rows}
    detail = {int(r["id"]): r["detail"] or "" for r in rows}
    text = {eid: f"{context[eid]} {detail[eid]}" for eid in ids}
    tokens = {eid: _supersession_tokens(text[eid]) for eid in ids}
    df: dict[str, int] = {}
    for toks in tokens.values():
        for word in toks:
            df[word] = df.get(word, 0) + 1
    n_docs = len(ids)
    idf = {word: math.log((n_docs + 1) / (count + 1)) + 1 for word, count in df.items()}

    item_eps: dict[str, list[int]] = {}
    item_ids: dict[int, set[str]] = {}
    for r in conn.execute("SELECT episode_id, item_id FROM episode_items").fetchall():
        eid = int(r["episode_id"])
        if eid in text:
            item_eps.setdefault(r["item_id"], []).append(eid)
            item_ids.setdefault(eid, set()).add(r["item_id"])

    links: dict[int, set[int]] = {}

    def link(old: int, new: int) -> None:
        if old < new and old in text:
            links.setdefault(old, set()).add(new)

    explicit_eps: set[int] = set()
    for eid in ids:
        found = False
        for pattern in _EXPLICIT_SUPERSESSION_PATTERNS:
            for match in pattern.finditer(text[eid]):
                for old in (int(x) for x in re.findall(r"\d+", match.group(1))):
                    if old < eid:
                        link(old, eid)
                        found = True
        if found or _CORRECTION_MENTION_RE.search(text[eid]):
            explicit_eps.add(eid)

    for eid in ids:
        if eid in explicit_eps:
            continue
        ctx, det = context[eid], detail[eid]
        kind = None
        if _CORRECTION_START_RE.search(ctx) or _CORRECTION_START_RE.search(det):
            kind = "correction"
        elif len(det) <= 700 and len(item_ids.get(eid, ())) <= 2 and _OUTCOME_RE.search(f"{ctx} {det}"):
            kind = "outcome"
        if kind is None:
            continue
        candidates: set[int] = set()
        for iid in item_ids.get(eid, ()):
            candidates.update(o for o in item_eps.get(iid, ()) if o < eid)
        windows: list[set[str]] = []
        if kind == "outcome":
            full = f"{ctx} {det}"
            spans = [m.span() for m in re.finditer(r"[^.!?\n]+", full)]
            for match in _OUTCOME_RE.finditer(full):
                for lo, hi in spans:
                    if lo <= match.start() < hi:
                        # use the sentence containing the cue, clipped to a readable window
                        lo_w = max(lo, match.start() - 200)
                        hi_w = min(hi, match.end() + 200)
                        windows.append(_supersession_tokens(full[lo_w:hi_w]))
                        break
        for old in sorted(candidates):
            common = tokens[eid] & tokens[old]
            if not common:
                continue
            score = sum(idf[word] for word in common)
            jaccard = len(common) / max(1, len(tokens[eid] | tokens[old]))
            ok = False
            if kind == "correction":
                ok = score >= 55 and jaccard >= 0.15 and len(common) >= 5
            else:
                if score >= 55 and jaccard >= 0.10 and len(common) >= 5:
                    ok = any(len(common & window) >= 2 for window in windows)
                if not ok and _STALE_STATE_RE.search(text[old]):
                    ok = any(
                        sum(1 for word in (common & window) if df.get(word, 0) <= 8) >= 2
                        for window in windows
                    )
                if not ok and context[old].startswith("Answer to open question"):
                    if sum(1 for word in common if df.get(word, 0) <= 16) >= 2:
                        ok = True
            if ok:
                link(old, eid)
    return {old: sorted(new) for old, new in sorted(links.items())}


def _fresh_supersessors(eid: int, links: dict[int, list[int]]) -> list[int]:
    """Terminal (not themselves superseded) episodes that supersede `eid`."""
    if eid not in links:
        return []
    seen: set[int] = set()
    stack = list(links[eid])
    terminals: set[int] = set()
    while stack:
        nxt = stack.pop()
        if nxt in seen:
            continue
        seen.add(nxt)
        if nxt in links:
            stack.extend(links[nxt])
        else:
            terminals.add(nxt)
    return sorted(terminals) or sorted(seen)


def _supersedes_index(links: dict[int, list[int]]) -> dict[int, list[int]]:
    reverse: dict[int, set[int]] = {}
    for old, news in links.items():
        for new in news:
            reverse.setdefault(new, set()).add(old)
    return {new: sorted(olds) for new, olds in reverse.items()}


def _snippet_for(context: str, detail: str, query_text: str, width: int = 30) -> str:
    """A query-centred excerpt for an episode that did not come from FTS."""
    text = " ".join(f"{context} {detail}".split())
    words = list(re.finditer(r"\S+", text))
    if not words:
        return ""
    terms = [t for t in re.findall(r"[^\W_]+", query_text.lower()) if len(t) >= 2 and t not in _STOPWORDS]
    hits = [
        i for i, w in enumerate(words)
        if any(w.group(0).lower().strip(".,;:()[]«»'\"") == term for term in terms)
    ]
    center = 0
    if hits:
        counts = [(sum(1 for h in hits if abs(h - i) <= width // 2), -i) for i in hits]
        center = -max(counts)[1]
    lo = max(0, center - width // 2)
    hi = min(len(words), lo + width)
    return text[words[lo].start():words[hi - 1].end()] + ("…" if hi < len(words) else "")


def search(
    db_path: Path | str | None,
    query_text: str,
    *,
    scope: str = "all",
    limit: int = 15,
    vec_db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Words across episodes, items and documents, best match first, with the matching passage."""
    if not query_text or not query_text.strip():
        raise ValueError("query must not be empty")
    if scope not in ("all", "episodes", "items", "documents"):
        raise ValueError("scope must be one of: all, episodes, items, documents")
    lim = max(1, min(int(limit), 50))
    target = Path(db_path) if db_path is not None else config.DB_PATH
    vpath = config.vec_db_path(db_path) if vec_db_path is None else Path(vec_db_path)

    episodes_hits: list[dict[str, Any]] = []
    superseded_episodes: list[dict[str, Any]] = []
    items_hits: list[dict[str, Any]] = []
    doc_hits: list[dict[str, Any]] = []

    with contextlib.closing(connect(target)) as conn:
        if scope in ("all", "episodes"):
            rows = _run_fts(
                conn,
                """
                SELECT e.id, e.at, e.kind, e.source, e.actor, e.context,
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
                (max(lim, 30),),
            )
            links = _detect_supersessions(conn)
            supersedes = _supersedes_index(links)
            raw: list[dict[str, Any]] = [
                _clean({
                    "id": int(r["id"]),
                    "at": r["at"],
                    "kind": r["kind"],
                    "source": r["source"],
                    "actor": r["actor"],
                    "context": r["context"],
                    "snippet": r["snippet"],
                    "items": r["items"].split(",") if r["items"] else [],
                })
                for r in rows
            ]
            rank_of = {ep["id"]: i for i, ep in enumerate(raw)}
            inject_rank: dict[int, int] = {}
            for ep in raw:
                if ep["id"] in links:
                    for new_id in _fresh_supersessors(ep["id"], links):
                        inject_rank[new_id] = min(inject_rank.get(new_id, rank_of[ep["id"]]), rank_of[ep["id"]])
            entries = {ep["id"]: ep for ep in raw}
            missing = sorted(eid for eid in inject_rank if eid not in entries)
            if missing:
                ph = ",".join("?" for _ in missing)
                for r in conn.execute(
                    f"SELECT e.id, e.at, e.kind, e.source, e.actor, e.context, e.detail, "
                    f"(SELECT group_concat(item_id, ',') FROM episode_items WHERE episode_id = e.id) AS items "
                    f"FROM episodes e WHERE e.id IN ({ph}) ORDER BY e.id DESC",
                    tuple(missing),
                ).fetchall():
                    entries[int(r["id"])] = _clean({
                        "id": int(r["id"]),
                        "at": r["at"],
                        "kind": r["kind"],
                        "source": r["source"],
                        "actor": r["actor"],
                        "context": r["context"],
                        "snippet": _snippet_for(r["context"] or "", r["detail"] or "", query_text),
                        "items": r["items"].split(",") if r["items"] else [],
                    })
            order = sorted(
                entries,
                key=lambda eid: (
                    min(rank_of.get(eid, 10**6), inject_rank.get(eid, 10**6)),
                    0 if eid in rank_of else 1,
                    eid,
                ),
            )
            fresh_hits: list[dict[str, Any]] = []
            stale_hits: list[dict[str, Any]] = []
            for eid in order:
                entry = entries[eid]
                if eid in links:
                    stale = {
                        **entry,
                        "stale": True,
                        "superseded_by": _fresh_supersessors(eid, links),
                    }
                    if eid in supersedes:
                        stale["supersedes"] = supersedes[eid]
                    if len(stale_hits) < lim:
                        stale_hits.append(stale)
                    continue
                if eid in supersedes:
                    entry = {**entry, "supersedes": supersedes[eid]}
                if len(fresh_hits) < lim:
                    fresh_hits.append(entry)
            episodes_hits = fresh_hits
            superseded_episodes = stale_hits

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
                    entry["stale"] = True
                items_hits.append(entry)
            if scope == "all" and episodes_hits and supersedes:
                query_terms = {
                    w for w in re.findall(r"[a-z0-9]+", query_text.lower())
                    if len(w) >= 3 and w not in _STOPWORDS
                }
                item_ids = [it["id"] for it in items_hits]
                ph_items = ",".join("?" for _ in item_ids)
                sup_ids = tuple(supersedes)
                ph_sup = ",".join("?" for _ in sup_ids)
                known = {e["id"] for e in episodes_hits} | {e["id"] for e in superseded_episodes}
                injected: list[dict[str, Any]] = []
                for r in conn.execute(
                    f"""
                    SELECT e.id, e.at, e.kind, e.source, e.actor, e.context, e.detail,
                           (SELECT group_concat(item_id, ',') FROM episode_items WHERE episode_id = e.id) AS items
                    FROM episodes e
                    JOIN episode_items ei ON ei.episode_id = e.id
                    WHERE ei.item_id IN ({ph_items}) AND e.id IN ({ph_sup}) AND e.kind <> 'sleep'
                    ORDER BY e.id DESC LIMIT 12
                    """,
                    (*tuple(item_ids), *sup_ids),
                ).fetchall():
                    eid = int(r["id"])
                    if eid in known or eid not in supersedes or eid in links:
                        continue
                    body_words = {
                        w for w in re.findall(r"[a-z0-9]+", f"{r['context'] or ''} {r['detail'] or ''}".lower())
                        if len(w) >= 3
                    }
                    if len(query_terms & body_words) < 2:
                        continue
                    injected.append(_clean({
                        "id": eid,
                        "at": r["at"],
                        "kind": r["kind"],
                        "source": r["source"],
                        "actor": r["actor"],
                        "context": r["context"],
                        "snippet": _snippet_for(r["context"] or "", r["detail"] or "", query_text),
                        "items": r["items"].split(",") if r["items"] else [],
                        "supersedes": supersedes[eid],
                    }))
                    known.add(eid)
                if injected:
                    episodes_hits = injected + episodes_hits
                    episodes_hits = episodes_hits[:lim]

    if scope in ("all", "documents") and vpath.exists():
        with contextlib.closing(sqlite3.connect(str(vpath), timeout=5.0, isolation_level=None)) as vc:
            vc.row_factory = sqlite3.Row
            if vc.execute("SELECT 1 FROM sqlite_master WHERE name = 'doc_chunks_fts'").fetchone():
                rows = _run_fts(
                    vc,
                    """
                    SELECT c.path, d.name,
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
                    {"path": r["path"], "name": r["name"], "snippet": r["snippet"], "url": _doc_link(r["path"])}
                    for r in rows
                ]

    return {
        "episodes": episodes_hits,
        "superseded_episodes": superseded_episodes,
        "items": items_hits,
        "documents": doc_hits,
    }


ITEM_BODY_MAX_TOKENS = 70
SOURCE_ITEM_WEIGHT = 0.15
LOOP_TEXT_MAX_CHARS = 220
PACKET_MARGIN_TOKENS = 24

_WEEKDAY_ALIASES = {
    "monday": "mon", "mon": "mon", "tuesday": "tue", "tue": "tue", "tues": "tue",
    "wednesday": "wed", "wed": "wed", "thursday": "thu", "thu": "thu", "thur": "thu",
    "friday": "fri", "fri": "fri", "saturday": "sat", "sat": "sat", "sunday": "sun", "sun": "sun",
}


def _names_file_or_code(query_text: str, opaque: list[str]) -> bool:
    if opaque:
        return True
    if re.search(r"(?:^|\s)[\w./-]*[/\\][\w./-]+", query_text):
        return True
    if re.search(r"`[^`]+`", query_text):
        return True
    return bool(re.search(
        r"[\w-]+\.(?:pdf|txt|md|docx?|xlsx?|csv|json|tex|py|sh|yaml|yml|toml)\b", query_text, re.I
    ))


def _normalized_terms(text: str) -> set[str]:
    out: set[str] = set()
    for word in re.findall(r"[a-z0-9]+", (text or "").lower()):
        if len(word) < 2 or word in _STOPWORDS:
            continue
        if word in _WEEKDAY_ALIASES:
            out.add(_WEEKDAY_ALIASES[word])
        elif len(word) >= 6:
            out.add(word[:5])
        else:
            out.add(word)
    return out


def _matching_loops(conn: sqlite3.Connection, query_text: str) -> list[dict[str, Any]]:
    """Open loops whose text or item matches the query, best overlap and soonest first."""
    qterms = _normalized_terms(query_text)
    if not qterms:
        return []
    min_common = 2 if len(qterms) >= 2 else 1
    scored: list[tuple[int, str, int, dict[str, Any]]] = []
    for r in conn.execute("SELECT * FROM v_open_loops").fetchall():
        body_terms = _normalized_terms(r["text"])
        context_terms = (
            body_terms
            | _normalized_terms(r["item_title"] or "")
            | _normalized_terms(r["counterparty"] or "")
        )
        common = qterms & context_terms
        if len(common) < min_common:
            continue
        score = 2 * len(qterms & body_terms) + len(common)
        if score <= 0:
            continue
        due = r["due_at"] or r["remind_at"] or "~"
        scored.append((-score, due, int(r["id"]), _loop_out(r)))
    scored.sort(key=lambda item: (item[0], item[1], item[2]))
    return [item[3] for item in scored[:4]]


def _clip_loop(loop: dict[str, Any]) -> dict[str, Any]:
    text = loop.get("text") or ""
    if len(text) <= LOOP_TEXT_MAX_CHARS:
        return loop
    return {**loop, "text": text[:LOOP_TEXT_MAX_CHARS].rstrip() + " …", "clipped": True}


def recall(
    db_path: Path | str | None,
    query_text: str,
    budget: int = 1800,
    k: int = 6,
    *,
    vec_db_path: Path | str | None = None,
) -> dict[str, Any]:
    """What the vault knows about a question: matching items, their neighbours and open loops, newest episodes
    and document passages, packed into about `budget` tokens."""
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
            "SELECT id, kind, title, body, compiled_through FROM items WHERE status = 'active'"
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
                (max(12, 2 * k),),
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

        allow_source = _names_file_or_code(query_text, opaque)
        item_meta: dict[str, dict[str, Any]] = {}
        compiled: dict[str, int] = {}
        ranked: list[tuple[float, str, dict[str, float]]] = []
        for r in active_rows:
            item_id = r["id"]
            item_meta[item_id] = {
                "id": item_id,
                "kind": r["kind"],
                "title": r["title"],
                "body": r["body"],
            }
            compiled[item_id] = int(r["compiled_through"] or 0)
            v_sim = round(max(0.0, item_vec_scores.get(item_id, 0.0)) * 1.65, 4)
            slug_tokens = set(re.findall(r"[a-z0-9]+", item_id.lower())) | set(
                re.findall(r"[a-z0-9]+", r["title"].lower())
            )
            exact = 0.65 if terms & slug_tokens else 0.0
            fts_boost = 0.8 if item_id in item_fts_hits else 0.0
            opaque_boost = 2.0 if item_id in item_like_hits else 0.0
            total = round(v_sim + exact + fts_boost + opaque_boost, 4)
            if r["kind"] == "source" and not allow_source:
                total = round(total * SOURCE_ITEM_WEIGHT, 4)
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
                    top_items_full.append({**item_meta[iid]})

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
                attached_links.append({"src": link["src"], "rel": link["rel"], "dst": link["dst"]})
                attached_ids.update((link["src"], link["dst"]))

        neighbor_ids = sorted(iid for iid in attached_ids if iid in item_meta and iid not in top_set)
        attached_items_full = [item_meta[iid] for iid in neighbor_ids]

        unfolded = {r["item_id"]: int(r["newer_episodes"]) for r in conn.execute(
            "SELECT item_id, newer_episodes FROM v_unfolded").fetchall()}
        for it in top_items_full + attached_items_full:
            it.pop("score", None)
            it.pop("via", None)
            if unfolded.get(it["id"]):
                it["newer_episodes"] = unfolded[it["id"]]
                it["stale"] = True  # the page is older than the ledger: newer_episodes win, lens(id) has the rest

        loops_by_item: dict[str, list[dict[str, Any]]] = {}
        loop_targets = top_set | set(neighbor_ids)
        if loop_targets:
            ph_loop = ",".join("?" for _ in loop_targets)
            for r in conn.execute(
                f"SELECT * FROM v_open_loops WHERE item_id IN ({ph_loop}) OR counterparty_id IN ({ph_loop})",
                (*tuple(loop_targets), *tuple(loop_targets)),
            ).fetchall():
                loop = _loop_out(r)
                for key in {r["item_id"], r["counterparty_id"]} & loop_targets:
                    loops_by_item.setdefault(key, []).append(loop)

        links = _detect_supersessions(conn)
        supersedes = _supersedes_index(links)
        ranked_candidates: list[tuple[int, int, int]] = []
        seen_candidates: set[int] = set()

        def consider(eid: int, tier: int) -> None:
            def push(ep_id: int, prio: int) -> None:
                if ep_id not in seen_candidates:
                    seen_candidates.add(ep_id)
                    ranked_candidates.append((prio, len(ranked_candidates), ep_id))

            if eid in links:
                for fresh_id in _fresh_supersessors(eid, links):
                    push(fresh_id, 0)
                return
            push(eid, 1 if eid in supersedes else tier)

        for eid in direct_ep_ids:
            consider(eid, 2)
        for it in top_items_full:
            for r in conn.execute(
                """
                SELECT e.id FROM episodes e
                JOIN episode_items ei ON ei.episode_id = e.id
                WHERE ei.item_id = ? AND e.id > ? AND e.kind <> 'sleep'
                ORDER BY e.id DESC LIMIT 4
                """,
                (it["id"], compiled.get(it["id"], 0)),
            ).fetchall():
                consider(int(r["id"]), 3)
        if top_set:
            ph_top = ",".join("?" for _ in top_set)
            for r in conn.execute(
                f"""
                SELECT DISTINCT e.id
                FROM episodes e
                JOIN episode_items ei ON ei.episode_id = e.id
                WHERE ei.item_id IN ({ph_top}) AND e.kind <> 'sleep'
                ORDER BY e.at DESC, e.id DESC
                LIMIT ?
                """,
                (*tuple(top_set), max(3, k)),
            ).fetchall():
                consider(int(r["id"]), 4)
        ordered_candidates = [eid for _, _, eid in sorted(ranked_candidates)]

        ep_cols = "e.id, e.at, e.kind, e.source, e.actor, e.address, e.context, e.detail, e.uri"
        episodes_full: list[dict[str, Any]] = []
        if ordered_candidates:
            ph_ep = ",".join("?" for _ in ordered_candidates)
            by_id = {
                int(r["id"]): _clean(dict(r))
                for r in conn.execute(
                    f"SELECT {ep_cols} FROM episodes e WHERE e.id IN ({ph_ep})", tuple(ordered_candidates)
                ).fetchall()
            }
            for eid in ordered_candidates:
                if eid not in by_id:
                    continue
                ep = by_id[eid]
                if eid in supersedes:
                    ep["supersedes"] = supersedes[eid]
                episodes_full.append(ep)

        matching_loops = _matching_loops(conn, query_text)

    packet: dict[str, Any] = {"items": [], "attached_items": [], "links": [], "open_loops": [], "episodes": [],
                              "documents": []}
    used = _estimate_tokens(packet)
    # Documents are filled last; when a passage is relevant, everything before them leaves DOC_BUDGET_SHARE of the
    # budget free. Item pages are capped and stale pages omitted (newer episodes win), so the ledger always has room.
    cap = budget - PACKET_MARGIN_TOKENS
    own = max(60, cap - int(budget * DOC_BUDGET_SHARE)) if doc_hits else cap
    item_limit = max(k, 2)

    def packet_item(item: dict[str, Any]) -> dict[str, Any]:
        if item.get("newer_episodes"):
            return {key: value for key, value in item.items() if key != "body"} | {"page_omitted": True}
        return _fit_body(item, ITEM_BODY_MAX_TOKENS)

    for n, item in enumerate(top_items_full[:item_limit]):
        item = packet_item(item)
        cost = _estimate_tokens(item)
        if used + cost > own:
            if n:
                continue
            item = _fit_body(item, max(60, own - used))
            cost = _estimate_tokens(item)
        packet["items"].append(item)
        used += cost
    seen_loops: set[int] = set()
    item_loop_order = [it["id"] for it in packet["items"]]
    item_loop_order += [it["id"] for it in top_items_full[:item_limit] if it["id"] not in item_loop_order]
    item_loop_order += [it["id"] for it in attached_items_full]
    for loop in matching_loops + [lp for iid in item_loop_order for lp in loops_by_item.get(iid, [])]:
        loop = _clip_loop(loop)
        cost = _estimate_tokens(loop)
        if loop["id"] not in seen_loops and used + cost <= own:
            packet["open_loops"].append(loop)
            seen_loops.add(loop["id"])
            used += cost
        if len(packet["open_loops"]) >= 5:
            break
    for ep in episodes_full:
        if len(packet["episodes"]) >= 8:
            break
        cost = _estimate_tokens(ep)
        if used + cost > own:
            room = own - used
            if room < 60:
                continue
            detail = ep.get("detail") or ""
            while len(detail) > 180 and _estimate_tokens({**ep, "detail": detail}) > room:
                detail = detail[: max(180, int(len(detail) * 0.8))]
            if detail != (ep.get("detail") or ""):
                ep = {**ep, "detail": detail.rstrip() + " …", "clipped": True}
            cost = _estimate_tokens(ep)
        if used + cost <= own:
            packet["episodes"].append(ep)
            used += cost
    for item in attached_items_full:
        item = packet_item(item)
        cost = _estimate_tokens(item)
        if used + cost <= own:
            packet["attached_items"].append(item)
            used += cost
    shown = {it["id"] for it in packet["items"]} | {it["id"] for it in packet["attached_items"]}
    for link in attached_links:
        if link["src"] in shown and link["dst"] in shown:
            cost = _estimate_tokens(link)
            if used + cost <= own:
                packet["links"].append(link)
                used += cost
    for doc in doc_hits:
        cost = _estimate_tokens(doc)
        if used + cost > cap:
            doc = _fit_passage(doc, cap - used)
            if doc is None:
                continue
            cost = _estimate_tokens(doc)
        packet["documents"].append(doc)
        used += cost
    return {key: value for key, value in packet.items() if value}


# ---- Ledger: observe, lens, wake, tx ----

NOW_SQL = "strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"
_PHONE_LIKE_RE = re.compile(r"^[+()\d][\d\s().\-]{6,}$")
_LOOP_FIELDS = ("id", "kind", "text", "item_id", "item_title", "counterparty", "due_at", "remind_at", "overdue")


def _clean(row: dict[str, Any]) -> dict[str, Any]:
    """A row as a reader wants it: no empty fields."""
    return {k: v for k, v in row.items() if v is not None and v != "" and v != []}


def _loop_out(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    """An open loop: what it is, what it is about, with whom, and when. `overdue` only when it is."""
    loop = _clean({k: row[k] for k in _LOOP_FIELDS})
    if not loop.get("overdue"):
        loop.pop("overdue", None)
    return loop


def _normalize_address(address: str | None) -> str | None:
    if address is None:
        return None
    value = address.strip().lower()
    if not value:
        return None
    # A phone or chat id may arrive spaced ('+20 10 01092596'); store it compact so the same sender matches.
    if "@" not in value and _PHONE_LIKE_RE.match(value):
        compact = re.sub(r"[^\d+]", "", value)
        if len(re.sub(r"\D", "", compact)) >= 8:
            return compact
    return value


def observe(
    db_path: Path | str | None,
    detail: str,
    *,
    context: str = "",
    source: str = "assistant",
    kind: str = "note",
    actor: str | None = None,
    address: str | None = None,
    items: list[str] | dict[str, str] | None = None,
    at: str | None = None,
    uri: str | None = None,
    vec_db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Append one episode to the ledger, bound to its items, in one transaction."""
    if not detail or not detail.strip():
        raise ValueError("detail must not be empty")
    target = Path(db_path) if db_path is not None else config.DB_PATH
    roles = items if isinstance(items, dict) else {i: "about" for i in (items or [])}
    normalized = _normalize_address(address)
    with contextlib.closing(connect(target)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute(
                f"INSERT INTO episodes(at, kind, source, context, detail, uri, actor, address) "
                f"VALUES (COALESCE(?, {NOW_SQL}), ?, ?, ?, ?, ?, ?, ?)",
                (at, kind, source, context, detail, uri, actor, normalized),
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
    out: dict[str, Any] = {"episode_id": episode_id, "bound": [i for i in roles if i not in unknown]}
    if unknown:
        out["unknown_items"] = unknown
    return out


def _loops(conn: sqlite3.Connection, where: str, params: tuple = ()) -> list[dict[str, Any]]:
    return [_loop_out(r) for r in conn.execute(f"SELECT * FROM v_open_loops WHERE {where}", params).fetchall()]


def lens(
    db_path: Path | str | None,
    item_id: str,
    episodes: int = 50,
    *,
    include_related: bool = True,
) -> dict[str, Any]:
    """An item as it stands now: its page together with everything recorded since the page was written.

    Episodes newer than the page come first and override it where they differ.
    """
    target = Path(db_path) if db_path is not None else config.DB_PATH
    with contextlib.closing(connect(target)) as conn:
        it = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
        if it is None:
            raise ValueError(f"no item {item_id!r}")
        ep_cols = "e.id, e.at, e.kind, e.source, e.actor, e.address, e.context, e.detail, e.uri"
        newer = [_clean(dict(r)) for r in conn.execute(
            f"SELECT {ep_cols} FROM episodes e JOIN episode_items ei ON ei.episode_id = e.id "
            "WHERE ei.item_id = ? AND e.id > ? AND e.kind <> 'sleep' GROUP BY e.id ORDER BY e.id",
            (item_id, it["compiled_through"])).fetchall()]
        earlier = [_clean(dict(r)) for r in conn.execute(
            f"SELECT {ep_cols} FROM episodes e JOIN episode_items ei ON ei.episode_id = e.id "
            "WHERE ei.item_id = ? AND e.id <= ? AND e.kind <> 'sleep' GROUP BY e.id ORDER BY e.id DESC LIMIT ?",
            (item_id, it["compiled_through"], max(0, int(episodes)))).fetchall()]
        earlier_total = int(conn.execute(
            "SELECT count(DISTINCT e.id) FROM episodes e JOIN episode_items ei ON ei.episode_id = e.id "
            "WHERE ei.item_id = ? AND e.id <= ? AND e.kind <> 'sleep'",
            (item_id, it["compiled_through"])).fetchone()[0])
        links = [_clean(dict(r)) for r in conn.execute(
            "SELECT src, rel, dst, note FROM links WHERE status = 'active' AND (src = ? OR dst = ?) "
            "ORDER BY rel, src, dst", (item_id, item_id)).fetchall()]
        loops = _loops(conn, "item_id = ? OR counterparty_id = ?", (item_id, item_id))
        related: list[dict[str, Any]] = []
        if include_related:
            title_tokens = [
                tok for tok in re.findall(r"[^\W_]+", it["title"], re.UNICODE) if len(tok) >= 2
            ][:8]
            if title_tokens:
                match_expr = " OR ".join('"' + t.replace('"', '""') + '"' for t in title_tokens)
                related = [_clean(dict(r)) for r in _run_fts(
                    conn,
                    f"SELECT {ep_cols} FROM episodes_fts "
                    "JOIN episodes e ON e.id = episodes_fts.rowid "
                    "WHERE episodes_fts MATCH ? AND e.kind <> 'sleep' "
                    "AND NOT EXISTS (SELECT 1 FROM episode_items ei WHERE ei.episode_id = e.id AND ei.item_id = ?) "
                    "ORDER BY bm25(episodes_fts), e.id DESC LIMIT 5",
                    match_expr,
                    (item_id,),
                )]
    out = {
        "id": it["id"], "kind": it["kind"], "title": it["title"], "status": it["status"],
        "newer_episodes": newer, "open_loops": loops, "page": it["body"], "props": json.loads(it["props"]),
        "page_updated_at": it["updated_at"], "links": links, "earlier_episodes": earlier,
        "possibly_related": related,
    }
    if newer:
        out["note"] = f"{len(newer)} episode(s) are newer than the page; where they differ, they are right."
    if earlier_total > len(earlier):
        out["earlier_episodes_not_shown"] = earlier_total - len(earlier)
    return _clean(out)


def wake(db_path: Path | str | None, *, advance: bool = False) -> dict[str, Any]:
    """What the always-on agent should look at now. `pending` is false when nothing arrived, nothing is due and
    nothing was approved.

    With `advance`, the cursor moves past the episodes returned, the due loops are marked as raised and approved
    proposals become `executing`, so the next call does not return them again.
    """
    target = Path(db_path) if db_path is not None else config.DB_PATH
    with contextlib.closing(connect(target)) as conn:
        new = [_clean(dict(r)) for r in conn.execute("SELECT * FROM v_wake_episodes LIMIT 200").fetchall()]
        due = [_loop_out(r) for r in conn.execute("SELECT * FROM v_wake_loops").fetchall()]
        approved = [_clean(dict(r)) for r in conn.execute(
            "SELECT id, title, summary, prepared, execute, answer, loop_id, created_at, decided_at, expires_at "
            "FROM proposals WHERE status = 'approved' ORDER BY id").fetchall()]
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
        out["recently_told"] = [_clean(dict(r)) for r in conn.execute(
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
