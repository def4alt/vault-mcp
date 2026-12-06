# vault-mcp

SQLite-first personal memory MCP server over Streamable HTTP. The record is an append-only ledger of episodes,
each stamped with how far its source can be trusted; items, open loops and links are built on top of it.

## Storage model

Two SQLite databases (WAL mode, `STRICT` tables):

- **`vault.db`**, managed by numbered forward-only migrations (`sql/migrations/`, tracked by `PRAGMA user_version`):
  - `episodes` is the ledger: what was observed, when, from which `source`, by which `actor`, with `address` and
    `auth` (the sender and the ingest's authentication result) and `trust`. The four levels are `user` (Andrii's own
    words and channels), `known` (an address in `identities`, or an authenticated institutional sender), `agent`
    (an agent wrote it), and `unverified` (cold, bulk or otherwise unproven). Triggers refuse edits and deletes;
    only `trust` and `confidence` can change.
  - `items` are the things the ledger is about. A body is a page written at some point; `compiled_through` is the
    last episode it takes into account, and a trigger keeps every earlier page in `item_revisions`.
  - `loops` hold everything waiting on someone or on a date (reminder, commitment, waiting_on, deadline,
    open_question, standing_rule), with a counterparty, `due_at` and `remind_at`.
  - `links` are typed edges (an acyclic `requires` DAG is enforced), `identities` map sender addresses to people
    and trust, `agent_notes`, `outbox` and `proposals` (what it prepared and carries out once approved) belong to
    the always-on agent (a proposal can no longer be approved after `expires_at`, 72 hours), `cursors` mark job
    progress.
  - `goals` is the heartbeat's queue: one runnable increment with acceptance criteria, a verify command, an
    autonomy class and a lease. An attempt is an OpenCode session (`session_id`) plus one audit episode; the
    vault keeps no copy of what OpenCode already records. `v_heartbeat` shows the queue.
  - Deterministic views: `v_open_loops`, `v_unfolded`, `v_wake_episodes`, `v_wake_loops`, `v_heartbeat`, `v_active_items`,
    `v_cooccurrence`, `v_concept_state`, `v_review_queue`, `v_study_next`.
    Extra views in `$VAULT_ROOT/usr/views/*.sql` are loaded over them.
  - FTS5 indexes: `episodes_fts` and `items_fts` in `vault.db`, plus `doc_chunks_fts` in `vectors.db`.
- **`vectors.db`** holds rebuildable scalar-quantized `int8` embeddings (`items_vec`, `episodes_vec`) and the
  documents index (`documents`, `doc_chunks`, `doc_chunks_fts`: extracted passages of every file under `$DOCS_ROOT`, refreshed every
  `DOCS_SYNC_SECONDS`) with `blake2b` `content_hash` dirty tracking, attached read-only to SQL as `vec`. Excluded
  from canonical backups and rebuildable anytime with `vault-rebuild-vectors`.

## MCP tools & CLI

A thin `vault` CLI (`vault search`, `vault lens`, `vault recall`, `vault observe`, `vault sql`, `vault wake`, `vault loops`, `vault doc`, `vault seed-identities`, `vault exchange`, `vault restamp-trust`) wraps the same Streamable HTTP MCP tools:

- `observe(detail, context?, source?, kind?, actor?, address?, auth?, items?, at?, uri?, confidence?)`: append
  one episode bound to its items in one transaction. Trust is stamped here from the sender: an agent source is
  `agent`, one of Andrii's own addresses is `user`, an address in `identities` carries that row's trust, and any
  other address is `known` only when `auth` contains a `dmarc=pass` result and its domain is in the institutional
  list. A From header alone never reaches `known`. When the local part was never observable, pass `@domain` (for
  example `@tum.de`) with the auth result: the domain is trusted, the person is not guessed.
- `seed_identities(dry_run=true)`: idempotently seed `identities` from Andrii's own addresses (kept outside this
  repository in `$VAULT_ROOT/usr/identities.json`) and from active person items whose page carries an address that
  matches the person's name.
- `record_exchange(address, item_id?, note?)`: the first reply in both directions makes an address `known`; the
  ingest calls it once per new contact. Until then a cold sender stays `unverified`.
- `restamp_trust(since?, senders?, auth?, dry_run=true)`: re-derive trust for existing episodes from a reviewed
  episode-id to sender map. Rows without an address and without a map entry are left alone.
- `search(query, scope='all', limit=15)`: FTS5 full-text search with BM25 snippets across episodes, items, and documents.
- `lens(item_id, episodes=50)`: an item as it stands now: episodes newer than its page first, open loops, the page,
  links, earlier episodes, and `possibly_related` unbound episodes.
- `recall(query, budget=1800, limit=6)`: hybrid `int8` vector KNN + FTS5 across `items` and `episodes`,
  exact slug/title boost, escaped `LIKE` fallback for opaque codes, 1-hop `requires`/`contradicts`/`part_of`/`relates`
  context, open loops, matching document passages (vector + FTS5), packed into a token budget. Items whose page is behind the
  ledger carry `newer_episodes`.
- `tx(statements)`: several SQL statements as one transaction under the same authorizer; a parameter `"$N.col"`
  takes a column from statement N's first row.
- `sql(query, params?, limit=100, cursor?)`: one parameterized SQL statement against `vault.db` (and read-only
  `vec.*` with `embed(text)` / `cosine(a, b)`) under a SQLite authorizer and timeout.
- `wake(advance=false)`: for the always-on agent: episodes other writers recorded since its cursor, loops that
  are due and proposals Andrii approved, with its notes, standing rules and recent outbox; `advance` moves the cursor and marks loops as raised.
- `file(action, path?, content?, content_base64?, name?, url?, offset=0, limit=20000)`: path-jailed file access
  inside `$VAULT_ROOT` (`read`, `write`, `delete`) and the ways a file comes in: `upload_link` (signed PUT URL +
  `curl -T` command), `fetch` (the server downloads a public URL), `put_blob` (small inline base64). All three file
  a content-addressed blob and return its `path`, `sha256`, `mime`, `filename` and download `url`.
- `document(path, offset=0, limit=20000)`: extracted text of a document under `$DOCS_ROOT` (PDF via `pdftotext`,
  Office, plain text; cached by content hash in `$CACHE_ROOT/text`) plus a signed download `url`.

## Uploads and downloads

File bytes move only through signed, expiring links (HMAC over `LINK_SECRET`), never through a model. `PUT /u/<ticket>/<name>` streams an upload into `$VAULT_ROOT/.incoming/` and files it under `blobs/` (`UPLOAD_MAX_BYTES`, default 8 GB; `FILES_QUOTA_BYTES`, default 30 GB). `/f/<blob>/<name>` (stored files) and `/d/<path>` (documents) are served by Caddy from disk after a `forward_auth` check against `/_verify`.

## Auth & environment

Supports FastMCP `MultiAuth` with GitHub OAuth (`ALLOWED_GITHUB_LOGINS`) and static bearer `API_KEYS`, guarded by `Gatekeeper` middleware and Prometheus metrics (`METRICS_PORT`).
