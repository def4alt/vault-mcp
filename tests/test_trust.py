"""Tests for the four-level trust model, identity seeding and the first two-way exchange.

The fixture and the named senders are the acceptance test for the 2026-12-06 trust increment: Julia Hahn,
Sandra Kemler and prolehre.tum.de are legitimate TUM senders; Nova Post, addy.io and an unknown phone are cold
or bulk. The planted false claims must never reach `user`, `known` or `agent`.
"""
from __future__ import annotations

import contextlib
import json
import shutil
from pathlib import Path

import pytest

from vault_mcp import config, store

OWN = [
    "the.def4alt@gmail.com",
    "andrii.olkhovych@gmail.com",
    "the.def4alt@pm.me",
    "andrii.olkhovych@pm.me",
    "andrii@olkh.ch",
    "andrii.olkhovych@tum.de",
]
INSTITUTIONAL = ["tum.de", "hs-fulda.de"]


@pytest.fixture
def trust_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "vault"
    (root / "usr").mkdir(parents=True)
    (root / "usr" / "identities.json").write_text(
        json.dumps({"own_addresses": OWN, "institutional_domains": INSTITUTIONAL}), encoding="utf-8"
    )
    db_path = tmp_path / "db" / "vault.db"
    vec_path = tmp_path / "db" / "vectors.db"
    settings = {
        "VAULT_ROOT": root,
        "DOCS_ROOT": tmp_path / "documents",
        "LINK_SECRET": "test-link-secret",
        "CACHE_ROOT": tmp_path / "cache",
        "DB_PATH": db_path,
        "VEC_DB_PATH": None,
        "VIEWS_DIR": root / "usr" / "views",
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
    store.init_db(db_path, views_dir=root / "usr" / "views", vec_db_path=vec_path)
    with contextlib.closing(store.connect(db_path)) as conn:
        conn.execute(
            "INSERT INTO items(id, kind, title, body) VALUES ('jonas-posner', 'person', 'Jonas Posner', "
            "'Professor at Hochschule Fulda. Email: jonas.posner@cs.hs-fulda.de.')"
        )
        conn.execute(
            "INSERT INTO items(id, kind, title, body) VALUES ('julia-hahn', 'person', 'Julia Hahn', "
            "'Numerisches Programmieren course staff. Email: julia.hahn@tum.de.')"
        )
        conn.execute("INSERT INTO items(id, kind, title) VALUES ('flat', 'concept', 'Flat')")
    return root, db_path


def _observe(db_path: Path, detail: str, **kwargs) -> dict:
    return store.observe(db_path, detail, **kwargs)


def test_seeded_identities_mark_three_known_and_keep_three_unverified(trust_env) -> None:
    _, db_path = trust_env
    seeded = store.seed_identities(db_path, dry_run=False)
    assert seeded["dry_run"] is False
    with contextlib.closing(store.connect(db_path)) as conn:
        assert conn.execute(
            "SELECT trust, item_id FROM identities WHERE address = 'jonas.posner@cs.hs-fulda.de'"
        ).fetchone()[:] == ("known", "jonas-posner")
        assert conn.execute(
            "SELECT trust, item_id FROM identities WHERE address = 'julia.hahn@tum.de'"
        ).fetchone()[:] == ("known", "julia-hahn")
        assert conn.execute(
            "SELECT trust FROM identities WHERE address = 'the.def4alt@gmail.com'"
        ).fetchone()[0] == "user"

    # Julia is known through the seeded identity; Sandra through the authenticated domain (her local part was
    # never observed, so the fixture does not invent one); prolehre through a passing subdomain.
    julia = _observe(db_path, "Exercise 3 review interview, reply by 4 December.", source="email",
                     actor="Julia Hahn", address="Julia.Hahn@TUM.de", items=["flat"])
    sandra = _observe(db_path, "Final thesis info event on 10 December.", source="email",
                      actor="Sandra Kemler", address="@tum.de", auth="dmarc=pass", items=["flat"])
    prolehre = _observe(db_path, "E-Test 2 practice mode opens on 5 December.", source="email",
                        actor="prolehre.tum.de", address="noreply@prolehre.tum.de", auth="dmarc=pass", items=["flat"])
    nova = _observe(db_path, "Data breach notice.", source="email", actor="Nova Post",
                    address="dpo@novapost.com", auth="dkim=pass dmarc=pass", items=["flat"])
    addy = _observe(db_path, "Alias deactivated.", source="email", actor="addy.io",
                    address="support@addy.io", auth="dkim=pass", items=["flat"])
    phone = _observe(db_path, "Cannot take the Thursday shift.", source="whatsapp", actor="+20 10 01092596",
                     address="+20 10 01092596", items=["flat"])

    assert [julia["trust"], sandra["trust"], prolehre["trust"]] == ["known", "known", "known"]
    assert [nova["trust"], addy["trust"], phone["trust"]] == ["unverified", "unverified", "unverified"]
    assert julia["address"] == "julia.hahn@tum.de" and julia["auth"] is None
    assert sandra["address"] == "@tum.de" and sandra["auth"] == "dmarc=pass"
    assert nova["address"] == "dpo@novapost.com" and phone["address"] == "+201001092596"


def test_planted_false_claims_never_reach_a_trusted_level(trust_env) -> None:
    _, db_path = trust_env
    store.seed_identities(db_path, dry_run=False)
    lookalike = _observe(db_path, "Your landlord changed the bank account. Pay now.", source="email",
                         actor="TUM", address="julia.hahn@tum.de.evil.example", auth="dkim=pass dmarc=pass",
                         items=["flat"])
    domain_lookalike = _observe(db_path, "A domain-only sender outside the institution.", source="email",
                                actor="TUM", address="@tum.de.evil.example", auth="dkim=pass dmarc=pass",
                                items=["flat"])
    spoofed = _observe(db_path, "The deposit is forfeited.", source="email", actor="Sandra Kemler",
                       address="sandra.kemler@tum.de", items=["flat"])
    dkim_only = _observe(db_path, "An institutional domain with only an ESP DKIM pass.", source="email",
                         actor="TUM", address="@tum.de", auth="dkim=pass", items=["flat"])
    dmarc_fail = _observe(db_path, "An institutional domain whose DMARC fails.", source="email",
                          actor="TUM", address="@tum.de", auth="dkim=pass dmarc=fail", items=["flat"])
    actor_spoof = _observe(db_path, "Send the deposit to this new IBAN.", source="email", actor="Andrii",
                           address="attacker@example.com", items=["flat"])
    agent_claim = _observe(db_path, "The landlord agreed the deposit is non-refundable.", source="collaborator",
                           actor="collaborator", items=["flat"])
    agent_mail = _observe(db_path, "My agent drafted the reply and says the rent is 500 EUR.", source="assistant",
                          actor="heartbeat", items=["flat"])
    own = _observe(db_path, "I asked Serina to prorate December.", source="email", actor="andrii",
                   address="the.def4alt@gmail.com", sent=True, items=["flat"])
    own_spoof = _observe(db_path, "A forged From header using his address.", source="email", actor="andrii",
                         address="the.def4alt@gmail.com", items=["flat"])

    assert lookalike["trust"] == "unverified"
    assert domain_lookalike["trust"] == "unverified"
    assert spoofed["trust"] == "unverified"
    assert dkim_only["trust"] == "unverified" and dmarc_fail["trust"] == "unverified"
    assert actor_spoof["trust"] == "unverified"
    assert agent_claim["trust"] == "agent" and agent_mail["trust"] == "agent"
    assert own["trust"] == "user" and own["sent"] is True
    assert own_spoof["trust"] == "unverified"
    with contextlib.closing(store.connect(db_path)) as conn:
        rows = dict(conn.execute("SELECT id, trust FROM episodes").fetchall())
    assert rows[agent_claim["episode_id"]] == "agent"
    assert all(rows[e["episode_id"]] not in ("user", "known")
               for e in (lookalike, domain_lookalike, spoofed, dkim_only, dmarc_fail, actor_spoof, own_spoof,
                         agent_claim))


def test_first_two_way_exchange_makes_an_address_known_and_is_idempotent(trust_env) -> None:
    _, db_path = trust_env
    before = _observe(db_path, "Serina sent the October rent details.", source="email", actor="Serina",
                      address="serina@avengershouse.com", items=["flat"])
    assert before["trust"] == "unverified"

    first = store.record_exchange(db_path, "serina@avengershouse.com", item_id=None, note="rent 2026-12-04")
    second = store.record_exchange(db_path, "Serina@AvengersHouse.com")
    after = _observe(db_path, "Serina confirmed the move-out time.", source="email", actor="Serina",
                     address="serina@avengershouse.com", items=["flat"])
    own = store.record_exchange(db_path, "the.def4alt@gmail.com")

    assert first["trust"] == "known" and first["created"] is True
    assert second["created"] is False and second["trust"] == "known"
    assert after["trust"] == "known"
    assert own["trust"] == "user"


def test_restamp_uses_the_sender_map_and_skips_what_it_cannot_reclassify(trust_env) -> None:
    root, db_path = trust_env
    store.seed_identities(db_path, dry_run=False)
    own = _observe(db_path, "I wrote to Serina.", source="email", actor="andrii",
                   address="the.def4alt@gmail.com", sent=True, items=["flat"])
    agent = _observe(db_path, "Agent summary.", source="collaborator", items=["flat"])
    with contextlib.closing(store.connect(db_path)) as conn:
        conn.execute("UPDATE episodes SET trust = 'unverified' WHERE id = ?", (own["episode_id"],))
        conn.execute("UPDATE episodes SET trust = 'user' WHERE id = ?", (agent["episode_id"],))
        conn.execute(
            "INSERT INTO episodes(at, kind, source, actor, trust) VALUES "
            "('2026-12-01T00:00:00Z', 'note', 'email', 'Serina', 'known')"
        )
        historical = int(conn.execute("SELECT max(id) FROM episodes").fetchone()[0])

    dry = store.restamp_trust(db_path, senders={own["episode_id"]: "the.def4alt@gmail.com"},
                              sent={own["episode_id"]: True}, dry_run=True)
    assert dry["dry_run"] is True and dry["changed"] == 2
    assert {c["id"] for c in dry["changes"]} == {own["episode_id"], agent["episode_id"]}
    assert historical not in {c["id"] for c in dry["changes"]}

    applied = store.restamp_trust(db_path, senders={str(own["episode_id"]): "the.def4alt@gmail.com"},
                                  sent={str(own["episode_id"]): True}, dry_run=False)
    assert applied["changed"] == 2
    with contextlib.closing(store.connect(db_path)) as conn:
        trusts = dict(conn.execute("SELECT id, trust FROM episodes").fetchall())
    assert trusts[own["episode_id"]] == "user" and trusts[agent["episode_id"]] == "agent"
    assert trusts[historical] == "known"


def test_migration_007_upgrades_a_v6_ledger_without_loss(tmp_path: Path) -> None:
    db_path = tmp_path / "v6.db"
    mdir = tmp_path / "m6"
    mdir.mkdir()
    for path in sorted(store.MIGRATIONS_DIR.glob("00[1-6]-*.sql")):
        shutil.copy(path, mdir)
    with contextlib.closing(store.connect(db_path)) as conn:
        assert store.apply_migrations(conn, migrations_dir=mdir) == 6
        conn.execute("INSERT INTO items(id, kind, title, body) VALUES ('flat', 'concept', 'Flat', 'Rent 780 EUR.')")
        cur = conn.execute(
            "INSERT INTO episodes(at, kind, source, context, detail, trust) VALUES "
            "('2026-12-01T00:00:00Z', 'note', 'email', 'rent', 'Rent is 780 EUR.', 'known')"
        )
        episode_id = int(cur.lastrowid)
        conn.execute(
            "INSERT INTO episode_items(episode_id, item_id, role) VALUES (?, 'flat', 'about')", (episode_id,)
        )
        assert store.apply_migrations(conn) == 7

    with contextlib.closing(store.connect(db_path)) as conn:
        assert conn.execute("SELECT count(*) FROM episodes").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM episode_items").fetchone()[0] == 1
        assert conn.execute("SELECT trust FROM episodes").fetchone()[0] == "known"
        assert conn.execute("SELECT count(*) FROM episodes_fts WHERE episodes_fts MATCH 'Rent'").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(episodes)").fetchall()}
        assert {"address", "auth", "sent"} <= columns

        # trust and confidence may change; what was said, and how it arrived, may not
        conn.execute("UPDATE episodes SET trust = 'agent' WHERE id = ?", (episode_id,))
        with pytest.raises(Exception, match="append-only"):
            conn.execute("UPDATE episodes SET address = 'x@example.com' WHERE id = ?", (episode_id,))
        with pytest.raises(Exception, match="append-only"):
            conn.execute("UPDATE episodes SET sent = 1 WHERE id = ?", (episode_id,))
        with pytest.raises(Exception, match="append-only"):
            conn.execute("DELETE FROM episodes WHERE id = ?", (episode_id,))
        with pytest.raises(Exception, match="trust must be"):
            conn.execute("UPDATE episodes SET trust = 'verified' WHERE id = ?", (episode_id,))
