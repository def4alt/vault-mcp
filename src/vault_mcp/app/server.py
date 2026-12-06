"""Vault MCP server: sql, recall, file and document tools with MultiAuth + Gatekeeper middleware.

HTTP routes besides /mcp and OAuth:
    /_verify             Caddy's forward_auth check for signed /f (stored files) and /d (documents) downloads
    /u/<ticket>/<name>   PUT target of a signed upload link, streamed into blobs/
    /healthz
"""
from __future__ import annotations

import base64
import contextlib
import logging
import threading
import time
from typing import Any

import anyio
from fastmcp import FastMCP
from mcp import types as mt
from prometheus_client import start_http_server
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response

from .. import config, documents, embed, files, signing, store, uploads
from .auth import Gatekeeper, build_auth

log = logging.getLogger("vault-server")

INSTRUCTIONS = (
    "Andrii's personal knowledge vault on zorya. "
    "The record is an append-only ledger of episodes (what was observed, by whom, how far that source can be "
    "trusted); item pages are summaries and can be older than the ledger. "
    "The database (`vault.db`) has these tables: "
    "`items(id, kind, title, body, status, props, compiled_through, created_at, updated_at)` (`compiled_through` "
    "is the last episode id the page takes into account; every earlier page is kept in `item_revisions`), "
    "`links(src, rel, dst, weight, status, note, updated_at)`, "
    "`loops(id, kind, text, item_id, counterparty_id, due_at, remind_at, status, episode_id, last_raised_at, "
    "raise_count, created_at, closed_at)` (everything waiting on someone or on a date; kind: reminder, commitment, "
    "waiting_on, deadline, open_question, standing_rule; status: open, done, dropped), "
    "`episodes(id, at, kind, source, actor, address, auth, sent, trust, context, detail, confidence, uri)` "
    "(append-only; trust is user, known, agent, or unverified), "
    "`episode_items(episode_id, item_id, role)`, `identities(address, item_id, trust, note)`, "
    "`agent_notes(name, body, updated_at)`, `outbox(id, at, title, body, loop_id, dedup_key)`, "
    "`proposals(id, title, summary, prepared, execute, status, loop_id, episode_id, answer, result, created_at, "
    "expires_at, decided_at, closed_at)` (what the always-on agent prepared and will carry out once Andrii "
    "approves; status: proposed, approved, executing, done, failed, rejected; approval is refused after "
    "`expires_at`, 72 hours from creation), "
    "`goals(id, parent_item, title, objective, acceptance, verify_cmd, autonomy, allowed_paths, worktree, state, "
    "priority, origin, source_episode, source_loop, dedup_key, not_before, due_at, attempts, max_attempts, "
    "session_id, lease_until, block_reason, result, proposal_id, created_at, updated_at, closed_at)` (the "
    "heartbeat's queue of runnable increments; autonomy: read, explore, prepare, build; state: backlog, ready, "
    "running, review, blocked, done, dropped, killed; `session_id` is the OpenCode session of the current or last "
    "attempt, and each attempt ends in an episode with actor `heartbeat` and context `goal:<id>`) and "
    "`cursors(name, pos, updated_at)`. "
    "Built-in views: `v_open_loops`, `v_unfolded`, `v_wake_episodes`, `v_wake_loops`, `v_heartbeat`, "
    "`v_active_items`, `v_cooccurrence`, `v_concept_state`, `v_review_queue`, `v_study_next`. "
    "Full-text FTS5 tables: `episodes_fts`, `items_fts`, and `vec.doc_chunks_fts`. "
    "Vector tables in the rebuildable vector database are attached read-only as `vec` "
    "(`vec.items_vec`, `vec.episodes_vec`, and the documents index `vec.documents(path, folder, name, media, "
    "mime, size, sha256, chunks)` + `vec.doc_chunks(path, chunk, text, embedding)` + `vec.doc_chunks_fts`) "
    "with SQL functions `embed(text)` and `cosine(a, b)`.\n\n"
    "Tools:\n"
    "- `observe(detail, context?, source?, kind?, actor?, address?, auth?, sent?, items?, at?, uri?)`: append one "
    "episode bound to its items; trust is stamped from the sender (user, known, agent, unverified). This is the "
    "write that must always happen.\n"
    "- `seed_identities(dry_run=true)`: seed `identities` from Andrii's own addresses (in "
    "`$VAULT_ROOT/usr/identities.json`) and from active person items that carry an address; idempotent.\n"
    "- `record_exchange(address, item_id?, note?)`: record the first two-way exchange, which makes an address "
    "`known` and stamps its later mail from the `identities` row.\n"
    "- `search(query, scope='all', limit=15)`: FTS5 full-text search with BM25 snippets across episodes, items, and "
    "documents.\n"
    "- `lens(item_id, episodes=50)`: an item as it stands now: episodes newer than its page first (they override "
    "the page), "
    "open loops, the page, links, earlier episodes, and `possibly_related` unbound episodes. Read items through this.\n"
    "- `tx(statements)`: several SQL statements as one transaction; `\"$N.col\"` as a parameter takes a column "
    "from statement N's first row.\n"
    "- `wake(advance=false)`: what arrived, what is due and what Andrii approved since the always-on agent last "
    "looked.\n"
    "- `recall(query, budget=1800, limit=6)`: retrieve working memory (semantic vector + FTS5 + exact/opaque matches, "
    "1-hop attached neighbors, open loops, relevant episodes, and matching document passages) within a token budget. "
    "An item with `newer_episodes` has a page older than the ledger: read it with `lens`.\n"
    "- `sql(query, params?, limit=100, cursor?)`: run one parameterized SQL read or write statement; "
    "mutating statements delta-sync vector embeddings automatically.\n"
    "- `file(action, ...)`: files under `$VAULT_ROOT`: `read` (a stored blob returns a signed download `url`), "
    "`write`/`delete` under notes/ and usr/. Bringing a file in, never as bytes through the model: "
    "`upload_link` returns a signed PUT URL and a `curl -T` command for agents with a shell; `fetch` makes the "
    "server download a URL (e.g. a chat attachment's download link); `put_blob` takes small inline base64 only. "
    "Each returns the blob `path`, `sha256`, `mime`, `filename`; record it on an item's props.\n"
    "- `document(path, offset=0, limit=20000)`: read one of Andrii's documents (e.g. `University/x.pdf`) as "
    "extracted text, with a signed download `url`. List them with `SELECT path FROM vec.documents`.\n\n"
    "Resources: `vault://schema`, `vault://views`.\n"
    "Privacy: items with `json_extract(props, '$.private') = 1` are strictly private for helping Andrii directly; "
    "never quote or summarize them in CVs, emails, work docs, or external outputs."
)

vault = FastMCP("vault-tools")


def _annotations(title: str, *, read_only: bool, destructive: bool = False) -> mt.ToolAnnotations:
    return mt.ToolAnnotations(title=title, read_only_hint=read_only, destructive_hint=destructive)


@vault.tool(annotations=_annotations("Execute SQL query or statement", read_only=False, destructive=True))
async def sql(
    query: str,
    params: list[Any] | dict[str, Any] | None = None,
    limit: int = 100,
    cursor: str | None = None,
) -> dict[str, Any]:
    """Run one SQL query or write statement against vault.db (5s timeout, 100-row cap, cursor pagination)."""
    return await anyio.to_thread.run_sync(
        lambda: store.run_sql(
            config.DB_PATH,
            query,
            params=params,
            limit=limit,
            cursor=cursor,
            vec_db_path=config.vec_db_path(),
        )
    )


@vault.tool(annotations=_annotations("Record an observation", read_only=False))
async def observe(
    detail: str,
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
) -> dict[str, Any]:
    """Append one episode to the ledger: what was said or happened, with the exact values.

    source: where it came from (user, assistant, session, calendar, email, whatsapp, telegram, web, ...).
    actor: who said it. address: the sender's email address, phone number or chat id when it came from outside;
    when the local part was never observable, '@domain' with the auth result. trust (user, known, agent,
    unverified) is stamped from it. auth: the message's Authentication-Results summary
    (for example 'dkim=pass dmarc=pass'); an institutional domain reaches `known` only with a passing result.
    sent: true only when the episode came from the account's Sent folder; a From header alone is not enough.
    items: ids it concerns, or {id: role}. Unknown ids are reported, and the episode is kept either way.
    """
    return await anyio.to_thread.run_sync(
        lambda: store.observe(
            config.DB_PATH, detail, context=context, source=source, kind=kind, actor=actor, address=address,
            auth=auth, sent=sent, items=items, at=at, uri=uri, confidence=confidence, vec_db_path=config.vec_db_path(),
        )
    )


@vault.tool(annotations=_annotations("Seed identities from own addresses and person items", read_only=False))
async def seed_identities(dry_run: bool = True) -> dict[str, Any]:
    """Seed `identities` from Andrii's own addresses and from person items that already carry an address."""
    return await anyio.to_thread.run_sync(lambda: store.seed_identities(config.DB_PATH, dry_run=dry_run))


@vault.tool(annotations=_annotations("Record the first two-way exchange with an address", read_only=False))
async def record_exchange(address: str, item_id: str | None = None, note: str = "") -> dict[str, Any]:
    """A reply in both directions is evidence a From header is not: the address becomes `known` (or `user`)."""
    return await anyio.to_thread.run_sync(
        lambda: store.record_exchange(config.DB_PATH, address, item_id=item_id, note=note)
    )


@vault.tool(annotations=_annotations("Re-derive episode trust from a reviewed sender map", read_only=False))
async def restamp_trust(
    since: str | None = None,
    senders: dict[str, str] | None = None,
    auth: dict[str, str | None] | None = None,
    sent: dict[str, bool] | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Re-derive trust from a reviewed map of episode id to sender address, auth result and Sent-folder flag."""
    return await anyio.to_thread.run_sync(
        lambda: store.restamp_trust(config.DB_PATH, since=since, senders=senders, auth=auth, sent=sent,
                                    dry_run=dry_run)
    )


@vault.tool(annotations=_annotations("Full-text search across ledger, items, and documents", read_only=True))
async def search(query: str, scope: str = "all", limit: int = 15) -> dict[str, Any]:
    """FTS5 lexical search with BM25 snippets across episodes, items, and documents."""
    return await anyio.to_thread.run_sync(
        lambda: store.search(
            config.DB_PATH,
            query,
            scope=scope,
            limit=limit,
            vec_db_path=config.vec_db_path(),
        )
    )


@vault.tool(annotations=_annotations("Read an item through the lens", read_only=True))
async def lens(item_id: str, episodes: int = 50) -> dict[str, Any]:
    """An item as it stands now: episodes newer than its page (they override it), open loops, page, links."""
    return await anyio.to_thread.run_sync(lambda: store.lens(config.DB_PATH, item_id, episodes=episodes))


@vault.tool(annotations=_annotations("What arrived and what is due", read_only=False))
async def wake(advance: bool = False) -> dict[str, Any]:
    """New episodes since the always-on agent's cursor, due loops, approved proposals. advance=true moves on."""
    return await anyio.to_thread.run_sync(lambda: store.wake(config.DB_PATH, advance=advance))


@vault.tool(annotations=_annotations("Run SQL statements as one transaction", read_only=False, destructive=True))
async def tx(statements: list[dict[str, Any] | str]) -> dict[str, Any]:
    """Several SQL statements, all or nothing. Each is a string or {"query", "params"}; "$N.col" reuses a result."""
    return await anyio.to_thread.run_sync(
        lambda: store.run_tx(config.DB_PATH, statements, vec_db_path=config.vec_db_path())
    )


@vault.tool(annotations=_annotations("Retrieve Working Memory Packet", read_only=True))
async def recall(query: str, budget: int = 1800, limit: int = 6) -> dict[str, Any]:
    """Retrieve relevant items, 1-hop context links, open loops, and recent episodes within token budget."""
    return await anyio.to_thread.run_sync(
        lambda: store.recall(
            config.DB_PATH,
            query,
            budget=budget,
            k=limit,
            vec_db_path=config.vec_db_path(),
        )
    )


@vault.tool(annotations=_annotations("Read/write raw vault files", read_only=False, destructive=True))
async def file(
    action: str,
    path: str = "",
    content: str = "",
    content_base64: str = "",
    name: str = "",
    url: str = "",
    offset: int = 0,
    limit: int = files.DEFAULT_READ_LIMIT,
) -> dict[str, Any]:
    """Files under $VAULT_ROOT. action: read | write | delete | upload_link | fetch | put_blob.

    upload_link(name?) returns a signed PUT URL (valid 1 hour, any number of files) and a curl command;
    fetch(url, name?) downloads a public URL into blobs/; put_blob(content_base64, name) is for small
    inline content only. All three return the stored blob's path, sha256, size, mime, filename and url.
    """
    if action == "read":
        res = await anyio.to_thread.run_sync(
            lambda: files.read_file(config.VAULT_ROOT, path, offset=offset, limit=limit)
        )
        rel = str(res["path"])
        if rel.startswith("blobs/") and config.LINK_SECRET:
            res["url"] = signing.blob_link(rel)
        return res
    if action == "write":
        res = await anyio.to_thread.run_sync(lambda: files.write_file(config.VAULT_ROOT, path, content))
        rel = str(res["path"])
        if rel.startswith("usr/views/") and rel.endswith(".sql"):
            await anyio.to_thread.run_sync(lambda: store.reload_views(config.DB_PATH, config.VIEWS_DIR))
        return res
    if action == "upload_link":
        return uploads.new_upload_link(name)
    if action == "fetch":
        if not url:
            raise ValueError("fetch needs a url")
        return await anyio.to_thread.run_sync(lambda: uploads.fetch(url, name))
    if action == "put_blob":
        data = base64.b64decode("".join(content_base64.split()), validate=True)
        return await anyio.to_thread.run_sync(lambda: uploads.store_bytes(data, name or "file"))
    if action == "delete":
        res = await anyio.to_thread.run_sync(lambda: files.delete_file(config.VAULT_ROOT, path))
        rel = str(res["path"])
        if rel.startswith("usr/views/") and rel.endswith(".sql"):
            await anyio.to_thread.run_sync(lambda: store.reload_views(config.DB_PATH, config.VIEWS_DIR))
        return res
    raise ValueError(f"unsupported file action: {action}")


@vault.tool(annotations=_annotations("Read a document", read_only=True))
async def document(path: str, offset: int = 0, limit: int = files.DEFAULT_READ_LIMIT) -> dict[str, Any]:
    """Read one of Andrii's documents under the documents tree as extracted text, with a download url."""
    res = await anyio.to_thread.run_sync(lambda: documents.read(path, offset=offset, limit=limit))
    if config.LINK_SECRET:
        res["url"] = signing.document_link(str(res["path"]))
    return res


@vault.resource("vault://schema")
def resource_schema() -> str:
    """Canonical SQL schema and vector index DDL."""
    return store.schema_text()


@vault.resource("vault://views")
async def resource_views() -> str:
    """Currently active SQL view definitions."""
    return await anyio.to_thread.run_sync(lambda: store.views_text(config.DB_PATH))


async def healthz(_: Request) -> PlainTextResponse:
    def _check() -> bool:
        with contextlib.closing(store.connect(config.DB_PATH)) as conn:
            return (
                conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='items'").fetchone()
                is not None
            )

    ok = await anyio.to_thread.run_sync(_check)
    return PlainTextResponse("ok\n" if ok else "vault not initialized\n", status_code=200 if ok else 503)


async def verify(request: Request) -> Response:
    uri = request.headers.get("x-forwarded-uri", "")
    return Response(status_code=signing.verify(uri))


STATUS_TEXT = {403: "invalid upload link\n", 410: "upload link expired\n"}


async def put_file(request: Request) -> Response:
    """One file of an upload link, streamed into blobs/ before the response."""
    raw = request.scope["raw_path"].decode("latin-1") + "?" + request.scope["query_string"].decode("latin-1")
    status = signing.verify(raw)
    if status != 200:
        return PlainTextResponse(STATUS_TEXT.get(status, "forbidden\n"), status_code=status)
    length = int(request.headers.get("content-length") or 0)
    if length > config.UPLOAD_MAX_BYTES:
        return PlainTextResponse(f"larger than {config.UPLOAD_MAX_BYTES // 1024**2} MB\n", status_code=413)
    try:
        if length:
            await anyio.to_thread.run_sync(uploads.check_quota, length)
        result = await uploads.receive(request.stream(), request.path_params["name"])
    except ValueError as e:
        return PlainTextResponse(f"{e}\n", status_code=413)
    return JSONResponse(result, status_code=200 if result["duplicate"] else 201)


def build() -> FastMCP:
    """Construct the configured FastMCP server."""
    server = FastMCP("vault", instructions=INSTRUCTIONS, auth=build_auth(), middleware=[Gatekeeper()])
    server.mount(vault)
    server.custom_route("/healthz", methods=["GET"])(healthz)
    server.custom_route("/_verify", methods=["GET", "HEAD"])(verify)
    server.custom_route("/u/{ticket}/{name}", methods=["PUT"])(put_file)
    return server


def _startup_sync() -> None:
    try:
        embed.query("warm up")
        synced = store.sync_vectors(config.DB_PATH, vec_db_path=config.vec_db_path())
        log.info("background vector warmup complete (%d rows synced)", synced)
    except Exception:
        log.exception("background vector warmup failed")
    while True:
        try:
            documents.sync(config.vec_db_path())
            uploads.prune()
        except Exception:
            log.exception("documents index sync failed")
        if config.DOCS_SYNC_SECONDS <= 0:
            return
        time.sleep(config.DOCS_SYNC_SECONDS)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    store.init_db(config.DB_PATH, views_dir=config.VIEWS_DIR, vec_db_path=config.vec_db_path())
    threading.Thread(target=_startup_sync, daemon=True).start()
    if config.METRICS_PORT:
        start_http_server(config.METRICS_PORT)
    build().run(transport="http", host="0.0.0.0", port=config.PORT, path="/mcp")
