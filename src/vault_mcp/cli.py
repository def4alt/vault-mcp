"""Thin CLI client over Vault's Streamable HTTP MCP server."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

DEFAULT_URL = "https://vault.def4alt.com/mcp"
DEFAULT_ENV_FILE = Path.home() / ".config" / "vault-mcp" / "env"


def _load_env_file(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip("'\"")
    return out


def resolve_endpoint() -> tuple[str, str]:
    file_env = _load_env_file(DEFAULT_ENV_FILE)
    url = os.environ.get("VAULT_MCP_URL") or file_env.get("VAULT_MCP_URL") or DEFAULT_URL
    token = os.environ.get("VAULT_MCP_TOKEN") or file_env.get("VAULT_MCP_TOKEN") or ""
    if not token:
        raise ValueError(f"VAULT_MCP_TOKEN not set in environment or {DEFAULT_ENV_FILE}")
    return url, token


async def _call_remote(url: str, token: str, tool: str, args: dict[str, Any]) -> Any:
    headers = {"Authorization": f"Bearer {token}"}
    async with Client(StreamableHttpTransport(url, headers=headers)) as client:
        res = await client.call_tool(tool, args)
        return res.structured_content if res.structured_content is not None else res.data


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="vault", description="CLI over the Vault MCP server")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("search", help="Full-text search across episodes, items, and documents")
    s.add_argument("query")
    s.add_argument("--scope", choices=("all", "episodes", "items", "documents"), default="all")
    s.add_argument("--limit", type=int, default=15)

    ln = sub.add_parser("lens", help="Read an item as it stands now")
    ln.add_argument("item_id")
    ln.add_argument("--episodes", type=int, default=50)

    rc = sub.add_parser("recall", help="Retrieve working memory within a token budget")
    rc.add_argument("query")
    rc.add_argument("--budget", type=int, default=1800)
    rc.add_argument("--limit", type=int, default=6)

    ob = sub.add_parser("observe", help="Append one episode to the ledger")
    ob.add_argument("detail")
    ob.add_argument("--context", default="")
    ob.add_argument("--source", default="assistant")
    ob.add_argument("--kind", default="note")
    ob.add_argument("--actor", default=None)
    ob.add_argument("--address", default=None)
    ob.add_argument("--auth", default=None, help="Authentication-Results summary, e.g. 'dkim=pass dmarc=pass'")
    ob.add_argument("--sent", action="store_true", help="the episode came from the account's Sent folder")
    ob.add_argument("--item", action="append", dest="items", default=[])
    ob.add_argument("--at", default=None)
    ob.add_argument("--uri", default=None)

    si = sub.add_parser("seed-identities", help="Seed identities from own addresses and person items")
    si.add_argument("--apply", action="store_true", help="write the rows (default: dry run)")

    ex = sub.add_parser("exchange", help="Record the first two-way exchange with an address")
    ex.add_argument("address")
    ex.add_argument("--item", default=None)
    ex.add_argument("--note", default="")

    rs = sub.add_parser("restamp-trust", help="Re-derive trust from a reviewed sender map (JSON)")
    rs.add_argument("--file", required=True,
                    help="JSON with senders {episode_id: address} and auth {episode_id: result}")
    rs.add_argument("--since", default=None, help="only episodes at or after this ISO time")
    rs.add_argument("--apply", action="store_true", help="write the changes (default: dry run)")

    sq = sub.add_parser("sql", help="Run one parameterized SQL statement")
    sq.add_argument("query")
    sq.add_argument("--param", action="append", dest="params", default=[])
    sq.add_argument("--limit", type=int, default=100)
    sq.add_argument("--cursor", default=None)

    wk = sub.add_parser("wake", help="Check or advance the always-on wake packet")
    wk.add_argument("--advance", action="store_true")

    lp = sub.add_parser("loops", help="List open loops (or only due loops)")
    lp.add_argument("--due", action="store_true")

    dc = sub.add_parser("doc", help="Read extracted text of a document")
    dc.add_argument("path")
    dc.add_argument("--offset", type=int, default=0)
    dc.add_argument("--limit", type=int, default=20000)
    return p


def _tool_and_args(ns: argparse.Namespace) -> tuple[str, dict[str, Any]]:
    if ns.cmd == "search":
        return "search", {"query": ns.query, "scope": ns.scope, "limit": ns.limit}
    if ns.cmd == "lens":
        return "lens", {"item_id": ns.item_id, "episodes": ns.episodes}
    if ns.cmd == "recall":
        return "recall", {"query": ns.query, "budget": ns.budget, "limit": ns.limit}
    if ns.cmd == "observe":
        args: dict[str, Any] = {
            "detail": ns.detail,
            "context": ns.context,
            "source": ns.source,
            "kind": ns.kind,
        }
        if ns.actor is not None:
            args["actor"] = ns.actor
        if ns.address is not None:
            args["address"] = ns.address
        if ns.auth is not None:
            args["auth"] = ns.auth
        if ns.sent:
            args["sent"] = True
        if ns.items:
            args["items"] = ns.items
        if ns.at is not None:
            args["at"] = ns.at
        if ns.uri is not None:
            args["uri"] = ns.uri
        return "observe", args
    if ns.cmd == "seed-identities":
        return "seed_identities", {"dry_run": not ns.apply}
    if ns.cmd == "exchange":
        args = {"address": ns.address, "note": ns.note}
        if ns.item is not None:
            args["item_id"] = ns.item
        return "record_exchange", args
    if ns.cmd == "restamp-trust":
        payload = json.loads(Path(ns.file).read_text(encoding="utf-8"))
        args = {
            "senders": payload.get("senders", {}),
            "auth": payload.get("auth", {}),
            "sent": payload.get("sent", {}),
            "dry_run": not ns.apply,
        }
        since = ns.since if ns.since is not None else payload.get("since")
        if since is not None:
            args["since"] = since
        return "restamp_trust", args
    if ns.cmd == "sql":
        args = {"query": ns.query, "limit": ns.limit}
        if ns.params:
            args["params"] = ns.params
        if ns.cursor is not None:
            args["cursor"] = ns.cursor
        return "sql", args
    if ns.cmd == "wake":
        return "wake", {"advance": ns.advance}
    if ns.cmd == "loops":
        view = "v_wake_loops" if ns.due else "v_open_loops"
        return "sql", {"query": f"SELECT * FROM {view}"}
    if ns.cmd == "doc":
        return "document", {"path": ns.path, "offset": ns.offset, "limit": ns.limit}
    raise ValueError(f"unknown command: {ns.cmd}")


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    ns = parser.parse_args(argv)
    try:
        url, token = resolve_endpoint()
        tool, args = _tool_and_args(ns)
        result = asyncio.run(_call_remote(url, token, tool, args))
    except Exception as err:
        print(f"vault: {err}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
