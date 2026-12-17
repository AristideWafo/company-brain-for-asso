"""Comprehensive unit and end-to-end anti-leak tests for the read-only MCP Gateway."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

# Ensure repository root is importable even if .venv's editable .pth is skipped.
_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import httpx
import jwt
import pytest
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from gateway.audit import AuditLogger
from gateway.auth import (
    JWT_ISSUER,
    JWT_TTL_SECONDS,
    AccessDeniedError,
    InvalidCredentialsError,
    TokenAuthenticator,
    UpstreamAuthError,
    issue_session_token,
    load_static_tokens,
    resolve_stdio_principal,
    verify_github_access_token,
    verify_oauth_state,
    verify_session_token,
)
from gateway.cli import build_parser, resolve_log_level
from gateway.cli import main as cli_main
from gateway.db import LevelDBPool, validate_user_level
from gateway.facets import chercher, chronologie, contexte, get_index, lire
from gateway.server import (
    GatewayConfig,
    _build_transport_security,
    create_http_app,
    create_mcp_server,
)
from schemas.db_contract import SQLITE_DDL


def _insert_entity(
    conn: sqlite3.Connection,
    *,
    entity_id: str,
    entity_type: str,
    niveau: int,
    date: str | None,
    title: str,
    resume: str,
    frontmatter: dict[str, object],
    body_md: str,
    source_path: str,
    raw_md: str | None = None,
) -> None:
    fm_json = json.dumps(frontmatter, ensure_ascii=False)
    fm_text = " ".join(f"{k} {v}" for k, v in frontmatter.items())
    full_raw = raw_md or f"---\nid: {entity_id}\ntype: {entity_type}\nniveau: {niveau}\n---\n{body_md}"
    conn.execute(
        """
        INSERT INTO entities (id, type, niveau, date, title, resume, frontmatter_json, body_md, raw_md, source_path)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (entity_id, entity_type, niveau, date, title, resume, fm_json, body_md, full_raw, source_path),
    )
    conn.execute(
        """
        INSERT INTO entities_fts (id, type, title, resume, body_md, frontmatter_text)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (entity_id, entity_type, title, resume, body_md, fm_text),
    )


def _create_multi_level_dbs(db_dir: Path) -> Path:
    db_dir.mkdir(parents=True, exist_ok=True)

    # --- Level 1 (public/member) ---
    n1 = sqlite3.connect(db_dir / "n1.db")
    n1.executescript(SQLITE_DDL)
    n1.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?)",
        ("index_markdown", "- `evenement/gala-annuel-2027`: Gala annuel 2027\n- `organisation/acme-corp`: Acme Corp"),
    )
    _insert_entity(
        n1,
        entity_id="evenement/gala-annuel-2027",
        entity_type="evenement",
        niveau=1,
        date="2027-05-15",
        title="Gala annuel 2027",
        resume="Gala annuel de l'association avec le partenaire Acme Corp.",
        frontmatter={
            "id": "evenement/gala-annuel-2027",
            "type": "evenement",
            "niveau": 1,
            "date": "2027-05-15",
            "lieu": "Paris",
            "partenaires": ["organisation/acme-corp"],
            "tags": ["gala", "public"],
        },
        body_md="Ouvert à tous les alumni et partenaires annoncés.",
        source_path="evenements/gala-annuel-2027.md",
    )
    _insert_entity(
        n1,
        entity_id="organisation/acme-corp",
        entity_type="organisation",
        niveau=1,
        date="2026-10-01",
        title="Acme Corp",
        resume="Partenaire officiel annoncé pour les événements 2027.",
        frontmatter={
            "id": "organisation/acme-corp",
            "type": "organisation",
            "niveau": 1,
            "categorie": "partenaire",
        },
        body_md="Acme Corp soutient l'association depuis 2026.",
        source_path="organisations/acme-corp.md",
    )
    _insert_entity(
        n1,
        entity_id="projet/ag-2027",
        entity_type="projet",
        niveau=1,
        date="2027-03-01",
        title="Assemblée générale 2027",
        resume="Préparation de l'assemblée générale annuelle.",
        frontmatter={"id": "projet/ag-2027", "type": "projet", "niveau": 1, "date": "2027-03-01"},
        body_md="Projet principal de gouvernance 2027.",
        source_path="projets/ag-2027.md",
    )
    _insert_entity(
        n1,
        entity_id="personne/camille-durand",
        entity_type="personne",
        niveau=1,
        date=None,
        title="Camille Durand",
        resume="Membre active du réseau alumni.",
        frontmatter={"id": "personne/camille-durand", "type": "personne", "niveau": 1},
        body_md="Promotion 2021.",
        source_path="personnes/camille-durand.md",
    )
    _insert_entity(
        n1,
        entity_id="reunion/2026-11-10-kickoff",
        entity_type="reunion",
        niveau=1,
        date="2026-11-10",
        title="Kickoff AG 2027",
        resume="Lancement public de l'AG 2027.",
        frontmatter={"id": "reunion/2026-11-10-kickoff", "type": "reunion", "niveau": 1, "date": "2026-11-10"},
        body_md="Annonce des grandes dates.",
        source_path="reunions/2026-11-10-kickoff.md",
    )
    n1.execute(
        "INSERT INTO edges (source_id, target_id, relation, niveau) VALUES (?, ?, ?, ?)",
        ("evenement/gala-annuel-2027", "organisation/acme-corp", "partenaires", 1),
    )
    n1.execute(
        "INSERT INTO edges (source_id, target_id, relation, niveau) VALUES (?, ?, ?, ?)",
        ("projet/ag-2027", "reunion/2026-11-10-kickoff", "reunions", 1),
    )
    # Adversarial dangling edge pointing to an N3-only entity: must NEVER leak at level 1/2.
    n1.execute(
        "INSERT INTO edges (source_id, target_id, relation, niveau) VALUES (?, ?, ?, ?)",
        ("evenement/gala-annuel-2027", "contribution/acme-gala-2027", "contributions", 1),
    )
    n1.commit()
    n1.close()

    # --- Level 2 (pole leaders) ---
    n2 = sqlite3.connect(db_dir / "n2.db")
    n2.executescript(SQLITE_DDL)
    n2.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?)",
        ("index_markdown", "- `reunion/2026-12-01-logistique`: Point logistique gala"),
    )
    _insert_entity(
        n2,
        entity_id="evenement/gala-annuel-2027",
        entity_type="evenement",
        niveau=2,
        date="2027-05-15",
        title="Gala annuel 2027",
        resume="Logistique et coordination opérationnelle du gala 2027.",
        frontmatter={
            "id": "evenement/gala-annuel-2027",
            "type": "evenement",
            "niveau": 2,
            "organisateurs": ["personne/camille-durand"],
            "logistique": "Traiteur réservé, capacité 200 places",
            "tags": ["gala", "logistique"],
        },
        body_md="Coordination traiteur, sonorisation et accueil des invités.",
        source_path="evenements/gala-annuel-2027.md",
    )
    _insert_entity(
        n2,
        entity_id="reunion/2026-12-01-logistique",
        entity_type="reunion",
        niveau=2,
        date="2026-12-01",
        title="Point logistique gala",
        resume="Réunion logistique sur le choix du traiteur et de la salle.",
        frontmatter={"id": "reunion/2026-12-01-logistique", "type": "reunion", "niveau": 2, "date": "2026-12-01"},
        body_md="Validation des devis traiteur sans montants financiers.",
        source_path="reunions/2026-12-01-logistique.md",
    )
    _insert_entity(
        n2,
        entity_id="decision/2026-12-05-traiteur",
        entity_type="decision",
        niveau=2,
        date="2026-12-05",
        title="Choix du traiteur gala",
        resume="Traiteur retenu par le pôle logistique.",
        frontmatter={"id": "decision/2026-12-05-traiteur", "type": "decision", "niveau": 2, "date": "2026-12-05"},
        body_md="Option végétarienne incluse.",
        source_path="decisions/2026-12-05-traiteur.md",
    )
    n2.execute(
        "INSERT INTO edges (source_id, target_id, relation, niveau) VALUES (?, ?, ?, ?)",
        ("evenement/gala-annuel-2027", "reunion/2026-12-01-logistique", "reunions", 2),
    )
    n2.execute(
        "INSERT INTO edges (source_id, target_id, relation, niveau) VALUES (?, ?, ?, ?)",
        ("evenement/gala-annuel-2027", "decision/2026-12-05-traiteur", "decisions", 2),
    )
    n2.execute(
        "INSERT INTO edges (source_id, target_id, relation, niveau) VALUES (?, ?, ?, ?)",
        ("evenement/gala-annuel-2027", "personne/camille-durand", "organisateurs", 2),
    )
    n2.execute(
        "INSERT INTO edges (source_id, target_id, relation, niveau) VALUES (?, ?, ?, ?)",
        ("projet/ag-2027", "decision/2026-12-05-traiteur", "decisions", 2),
    )
    n2.execute(
        """
        INSERT INTO tasks (task_id, projet_id, title, status, assignee, due_date, url, niveau)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "task-n2-1",
            "projet/ag-2027",
            "Réserver la salle AG",
            "in_progress",
            "personne/camille-durand",
            "2027-02-01",
            "https://github.com/org/repo/issues/12",
            2,
        ),
    )
    n2.commit()
    n2.close()

    # --- Level 3 (executive / confidential) ---
    n3 = sqlite3.connect(db_dir / "n3.db")
    n3.executescript(SQLITE_DDL)
    n3.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?)",
        ("index_markdown", "- `contribution/acme-gala-2027`: Contribution Acme 3 000 €"),
    )
    long_n3_notes = "\n".join(
        f"- Ligne budgétaire {i}: ventilation détaillée des postes du gala 2027." for i in range(1, 35)
    )
    _insert_entity(
        n3,
        entity_id="evenement/gala-annuel-2027",
        entity_type="evenement",
        niveau=3,
        date="2027-05-15",
        title="Gala annuel 2027",
        resume="Budget global et arbitrages exécutifs du gala 2027.",
        frontmatter={
            "id": "evenement/gala-annuel-2027",
            "type": "evenement",
            "niveau": 3,
            "budget": 15000,
            "arbitrage": "Validé par le bureau restreint",
            "tags": ["budget", "confidentiel"],
        },
        body_md=f"Budget plafonné à 15 000 €.\n{long_n3_notes}",
        source_path="evenements/gala-annuel-2027.md",
    )
    _insert_entity(
        n3,
        entity_id="contribution/acme-gala-2027",
        entity_type="contribution",
        niveau=3,
        date="2026-12-10",
        title="Contribution Acme Gala 2027",
        resume="Sponsoring Acme Corp de 3 000 € pour le gala 2027.",
        frontmatter={
            "id": "contribution/acme-gala-2027",
            "type": "contribution",
            "niveau": 3,
            "montant": 3000,
            "devise": "EUR",
            "organisation_contributrice": "organisation/acme-corp",
            "evenements": ["evenement/gala-annuel-2027"],
            "date_versement": "2027-01-15",
        },
        body_md="Convention signée avec Acme Corp pour un versement de 3 000 € (3000 EUR).",
        source_path="contributions/acme-gala-2027.md",
    )
    _insert_entity(
        n3,
        entity_id="decision/2026-12-16-partenariats-pole",
        entity_type="decision",
        niveau=3,
        date="2026-12-16",
        title="Arbitrage partenariats bureau",
        resume="Partenariats financiers validés uniquement en bureau restreint.",
        frontmatter={
            "id": "decision/2026-12-16-partenariats-pole",
            "type": "decision",
            "niveau": 3,
            "date": "2026-12-16",
            "confidentiel": True,
        },
        body_md="Pas de délégation financière avant l'AG.",
        source_path="decisions/2026-12-16-partenariats-pole.md",
    )
    n3.execute(
        "INSERT INTO edges (source_id, target_id, relation, niveau) VALUES (?, ?, ?, ?)",
        ("contribution/acme-gala-2027", "evenement/gala-annuel-2027", "evenements", 3),
    )
    n3.execute(
        "INSERT INTO edges (source_id, target_id, relation, niveau) VALUES (?, ?, ?, ?)",
        ("contribution/acme-gala-2027", "organisation/acme-corp", "organisation_contributrice", 3),
    )
    n3.execute(
        "INSERT INTO edges (source_id, target_id, relation, niveau) VALUES (?, ?, ?, ?)",
        ("evenement/gala-annuel-2027", "decision/2026-12-16-partenariats-pole", "decisions", 3),
    )
    n3.execute(
        """
        INSERT INTO tasks (task_id, projet_id, title, status, assignee, due_date, url, niveau)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "task-n3-1",
            "projet/ag-2027",
            "Valider le budget exécutif",
            "todo",
            "personne/camille-durand",
            "2027-01-15",
            "https://github.com/org/repo-n3/issues/4",
            3,
        ),
    )
    n3.commit()
    n3.close()
    return db_dir


@pytest.fixture()
def brain_db(tmp_path: Path) -> Path:
    return _create_multi_level_dbs(tmp_path / "db")


# ---------------------------------------------------------------------------
# 1. Physical read-only DB isolation tests
# ---------------------------------------------------------------------------


def test_validate_user_level_rejects_invalid() -> None:
    for invalid in (0, 4, -1, True, False, "1", None):
        with pytest.raises(PermissionError):
            validate_user_level(invalid)  # type: ignore[arg-type]


def test_physical_isolation_with_chmod_000_and_corrupt_higher_dbs(brain_db: Path) -> None:
    n2_path = brain_db / "n2.db"
    n3_path = brain_db / "n3.db"
    n3_path.write_bytes(b"NOT A VALID SQLITE FILE")
    os.chmod(n2_path, 0o000)
    os.chmod(n3_path, 0o000)
    try:
        # Level 1 MUST succeed without ever opening/stat'ing n2.db or n3.db.
        with LevelDBPool(brain_db, 1) as pool:
            assert pool.levels == (1,)
            # Read-only enforcement: writes must fail.
            conn = pool.get(1)
            assert conn is not None
            with pytest.raises(sqlite3.OperationalError):
                conn.execute("DELETE FROM entities")

        idx = get_index(brain_db, 1)
        assert "# INDEX (Niveau <= 1)" in idx
        assert "3 000" not in idx
        assert "logistique" not in idx

        res = contexte(brain_db, 1, "evenement/gala-annuel-2027")
        assert res["statut"] == "ok"
        assert res["niveaux_fusionnes"] == [1]
        assert "organisateurs" not in res["frontmatter"]
        assert "budget" not in res["frontmatter"]

        # Level 2 MUST fail closed if n2.db itself is unreadable (chmod 000).
        with pytest.raises(sqlite3.OperationalError):
            LevelDBPool(brain_db, 2)

        # Restore n2.db only; n3.db stays chmod 000 + invalid bytes -> Level 2 MUST succeed!
        os.chmod(n2_path, 0o644)
        with LevelDBPool(brain_db, 2) as pool2:
            assert pool2.levels == (1, 2)
        res2 = contexte(brain_db, 2, "evenement/gala-annuel-2027")
        assert res2["niveaux_fusionnes"] == [1, 2]
        assert "organisateurs" in res2["frontmatter"]
        assert "budget" not in res2["frontmatter"]
    finally:
        os.chmod(n2_path, 0o644)
        os.chmod(n3_path, 0o644)


# ---------------------------------------------------------------------------
# 2. Anti-leak, facet merging, search, chronology, budget tests
# ---------------------------------------------------------------------------


def test_level1_chercher_never_leaks_3000_or_n2_n3(brain_db: Path) -> None:
    for q in ("3000", "3 000", "3 000 €", "€", "traiteur", "arbitrage"):
        res = chercher(brain_db, 1, q)
        assert res["total"] == 0, f"Unexpected level-1 hit for {q!r}: {res}"

    acme_hits = chercher(brain_db, 1, "acme")
    ids = {hit["id"] for hit in acme_hits["resultats"]}
    assert ids == {"organisation/acme-corp", "evenement/gala-annuel-2027"}
    assert "contribution/acme-gala-2027" not in ids
    serialized = json.dumps(acme_hits, ensure_ascii=False)
    assert "3 000" not in serialized
    assert "3000" not in serialized
    assert "traiteur" not in serialized
    assert "budget" not in serialized
    for hit in acme_hits["resultats"]:
        assert hit["niveaux_visibles"] == [1]
        assert "\n" not in hit["ligne"]
        assert "\r" not in hit["ligne"]


def test_chercher_sanitizes_fts5_special_chars_and_deduplicates(brain_db: Path) -> None:
    for hostile in (
        "gala-annuel-2027",
        "evenement:gala OR *",
        '"unclosed quote',
        "gala* (test) -exclude",
        "---",
        "   ",
    ):
        res = chercher(brain_db, 2, hostile)
        assert res["statut"] == "ok"

    res_gala = chercher(brain_db, 2, "gala")
    gala_hits = [h for h in res_gala["resultats"] if h["id"] == "evenement/gala-annuel-2027"]
    assert len(gala_hits) == 1
    assert gala_hits[0]["niveaux_visibles"] == [1, 2]
    assert gala_hits[0]["niveau_max"] == 2
    assert "\n" not in gala_hits[0]["ligne"]

    # Type & date filters + cross-level facet merge when match is in N2 only
    filtered = chercher(brain_db, 3, "gala", types=["contribution"], depuis="2026-12-01")
    assert [h["id"] for h in filtered["resultats"]] == ["contribution/acme-gala-2027"]

    traiteur = chercher(brain_db, 2, "traiteur")
    gala_from_n2 = [h for h in traiteur["resultats"] if h["id"] == "evenement/gala-annuel-2027"]
    assert len(gala_from_n2) == 1
    assert gala_from_n2[0]["niveaux_visibles"] == [1, 2]


def test_level3_chercher_finds_3000(brain_db: Path) -> None:
    for q in ("3000", "3 000", "€"):
        res = chercher(brain_db, 3, q)
        ids = [h["id"] for h in res["resultats"]]
        assert "contribution/acme-gala-2027" in ids


def test_zero_existence_oracle_across_contexte_chronologie_lire(brain_db: Path) -> None:
    assert contexte(brain_db, 1, "contribution/acme-gala-2027") == contexte(
        brain_db, 1, "contribution/does-not-exist"
    )
    assert lire(brain_db, 1, "contribution/acme-gala-2027") == lire(
        brain_db, 1, "contribution/does-not-exist"
    )
    assert chronologie(brain_db, 1, "contribution/acme-gala-2027") == chronologie(
        brain_db, 1, "contribution/does-not-exist"
    )
    assert lire(brain_db, 1, "contribution/acme-gala-2027")["statut"] == "not_found"


def test_contexte_facet_merging_neighbors_and_budget_truncation(brain_db: Path) -> None:
    # Level 1: dangling edge to contribution/acme-gala-2027 MUST be hidden.
    ctx1 = contexte(brain_db, 1, "evenement/gala-annuel-2027", profondeur=2)
    neighbor_ids_1 = {v["id"] for v in ctx1["voisins"]}
    assert neighbor_ids_1 == {"organisation/acme-corp"}
    assert ctx1["frontmatter"]["tags"] == ["gala", "public"]

    # Level 3: merges N1+N2+N3 and exposes contribution/acme-gala-2027 (3 000 €) as neighbor.
    ctx3 = contexte(brain_db, 3, "evenement/gala-annuel-2027", profondeur=1, budget=2500)
    assert ctx3["niveaux_fusionnes"] == [1, 2, 3]
    assert ctx3["frontmatter"]["budget"] == 15000
    assert ctx3["frontmatter"]["lieu"] == "Paris"
    assert ctx3["frontmatter"]["tags"] == ["gala", "public", "logistique", "budget", "confidentiel"]
    neighbor_ids_3 = {v["id"] for v in ctx3["voisins"]}
    assert "contribution/acme-gala-2027" in neighbor_ids_3
    contrib_neighbor = next(v for v in ctx3["voisins"] if v["id"] == "contribution/acme-gala-2027")
    assert "3 000 €" in contrib_neighbor["resume"]

    # Token budget truncation test (budget=200 and floor clamp budget=50 -> >= 150)
    ctx_small = contexte(brain_db, 3, "evenement/gala-annuel-2027", profondeur=2, budget=200)
    assert ctx_small["tronque"] is True
    assert ctx_small["tokens_estimes"] <= 200
    assert len(json.dumps(ctx_small, ensure_ascii=False, indent=2)) / 4 <= 200
    # Verify hop-2 neighbor (projet/ag-2027 via decision/2026-12-05-traiteur) was reached before truncation
    ctx_hop2 = contexte(brain_db, 3, "evenement/gala-annuel-2027", profondeur=2, budget=4000)
    assert any(v["id"] == "projet/ag-2027" and v["distance"] == 2 for v in ctx_hop2["voisins"])

    ctx_floor = contexte(brain_db, 3, "evenement/gala-annuel-2027", profondeur=2, budget=50)
    assert ctx_floor["tronque"] is True
    assert ctx_floor["tokens_estimes"] <= 150


def test_chronologie_and_tasks_per_level(brain_db: Path) -> None:
    ch1 = chronologie(brain_db, 1, "projet/ag-2027")
    assert ch1["statut"] == "ok"
    assert [e["id"] for e in ch1["chronologie"]] == ["reunion/2026-11-10-kickoff"]

    ch3 = chronologie(brain_db, 3, "projet/ag-2027")
    dates = [e["date"] for e in ch3["chronologie"] if e["date"] is not None]
    assert dates == sorted(dates)
    ids3 = [e["id"] for e in ch3["chronologie"]]
    assert ids3 == [
        "reunion/2026-11-10-kickoff",
        "decision/2026-12-05-traiteur",
        "task-n3-1",
        "task-n2-1",
    ]

    ch3_since = chronologie(brain_db, 3, "projet/ag-2027", depuis="2027-01-01")
    assert [e["id"] for e in ch3_since["chronologie"]] == ["task-n3-1", "task-n2-1"]


def test_lire_returns_only_authorized_raw_md(brain_db: Path) -> None:
    doc1 = lire(brain_db, 1, "evenement/gala-annuel-2027")
    assert doc1["niveaux_visibles"] == [1]
    assert len(doc1["facettes"]) == 1
    assert "15 000" not in doc1["contenu_fusionne"]

    doc3 = lire(brain_db, 3, "contribution/acme-gala-2027")
    assert doc3["statut"] == "ok"
    assert doc3["niveaux_visibles"] == [3]
    assert "3 000 €" in doc3["contenu_fusionne"]


# ---------------------------------------------------------------------------
# 3. Authentication, JWT TTL, static tokens & GitHub OAuth tests
# ---------------------------------------------------------------------------


def test_jwt_and_static_tokens_security() -> None:
    secret = "super-secret-signing-key-32-bytes-minimum!!"
    now = 1_760_000_000
    tok, exp = issue_session_token("alice", 2, secret=secret, now=now)
    assert exp - now == JWT_TTL_SECONDS

    principal = verify_session_token(tok, secret=secret, now=now + 100)
    assert principal is not None
    assert principal.user == "alice"
    assert principal.level == 2

    # Expired after 1h
    assert verify_session_token(tok, secret=secret, now=now + 3600) is None
    # Wrong secret
    assert verify_session_token(tok, secret="wrong-secret-key-32-bytes-minimum!", now=now + 10) is None
    # alg=none forgery
    none_tok = jwt.encode({"sub": "alice", "level": 3, "exp": now + 100}, "", algorithm="none")
    assert verify_session_token(none_tok, secret=secret, now=now) is None
    # TTL > 3600 rejected even if signed with valid secret
    long_tok = jwt.encode(
        {"iss": JWT_ISSUER, "sub": "alice", "level": 3, "iat": now, "exp": now + 7200},
        secret,
        algorithm="HS256",
    )
    assert verify_session_token(long_tok, secret=secret, now=now + 10) is None
    # Missing iss / wrong iss / missing iat rejected
    no_iss = jwt.encode({"sub": "alice", "level": 3, "iat": now, "exp": now + 100}, secret, algorithm="HS256")
    assert verify_session_token(no_iss, secret=secret, now=now + 10) is None
    wrong_iss = jwt.encode(
        {"iss": "other-issuer", "sub": "alice", "level": 3, "iat": now, "exp": now + 100},
        secret,
        algorithm="HS256",
    )
    assert verify_session_token(wrong_iss, secret=secret, now=now + 10) is None
    no_iat = jwt.encode(
        {"iss": JWT_ISSUER, "sub": "alice", "level": 3, "exp": now + 100},
        secret,
        algorithm="HS256",
    )
    assert verify_session_token(no_iat, secret=secret, now=now + 10) is None

    # Weak or CHANGE_ME secrets rejected
    for weak in ("short-secret", "CHANGE_ME_with_more_than_32_bytes_here!", "change_me_lowercase_32_bytes_minimum"):
        with pytest.raises(ValueError):
            issue_session_token("alice", 1, secret=weak)
        with pytest.raises(ValueError):
            verify_session_token(tok, secret=weak)

    # Static tokens disabled when unset/empty; supports dict/list and 'user' or 'sub'
    assert load_static_tokens(None) == ()
    assert load_static_tokens("   ") == ()
    entries = load_static_tokens('{"tok_n1_abc": {"user": "test-alumni", "level": 1}}')
    sub_entries = load_static_tokens('{"tok_n1_sub": {"sub": "sub-alumni", "level": 1}}')
    list_entries = load_static_tokens('[{"token": "tok_n2_xyz", "sub": "lead", "level": 2}]')
    auth = TokenAuthenticator(jwt_secret=secret, static_tokens=(*entries, *sub_entries, *list_entries))
    assert auth.authenticate_bearer("tok_n1_abc") is not None
    sub_principal = auth.authenticate_bearer("tok_n1_sub")
    assert sub_principal is not None and sub_principal.user == "sub-alumni"
    lead_principal = auth.authenticate_bearer("tok_n2_xyz")
    assert lead_principal is not None and lead_principal.user == "lead"
    assert auth.authenticate_bearer("tok_n1_wrong") is None


@pytest.mark.asyncio
async def test_github_team_verification() -> None:
    def make_transport(user_login: str, memberships: dict[str, tuple[int, dict[str, str]]]) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            auth = request.headers.get("Authorization", "")
            if auth == "Bearer bad_token":
                return httpx.Response(401, json={"message": "Bad credentials"})
            if request.url.path == "/user":
                return httpx.Response(200, json={"login": user_login})
            for slug in ("niveau-3", "niveau-2", "niveau-1"):
                if request.url.path == f"/orgs/my-asso/teams/{slug}/memberships/{user_login}":
                    status, body = memberships.get(slug, (404, {"message": "Not Found"}))
                    return httpx.Response(status, json=body)
            return httpx.Response(404, json={"message": "Not Found"})

        return httpx.MockTransport(handler)

    login, level = await verify_github_access_token(
        "gho_good",
        github_org="my-asso",
        transport=make_transport("bob", {"niveau-2": (200, {"state": "active"})}),
    )
    assert (login, level) == ("bob", 2)

    # Pending membership does NOT grant access
    with pytest.raises(AccessDeniedError):
        await verify_github_access_token(
            "gho_good",
            github_org="my-asso",
            transport=make_transport("eve", {"niveau-2": (200, {"state": "pending"})}),
        )

    # Invalid GitHub token -> 401
    with pytest.raises(InvalidCredentialsError):
        await verify_github_access_token(
            "bad_token",
            github_org="my-asso",
            transport=make_transport("bob", {}),
        )

    # HTTP 429 or 5xx during team lookup -> UpstreamAuthError (503 / 502), NOT AccessDeniedError (403)
    with pytest.raises(UpstreamAuthError) as exc_429:
        await verify_github_access_token(
            "gho_good",
            github_org="my-asso",
            transport=make_transport("bob", {"niveau-3": (429, {"message": "rate limited"})}),
        )
    assert exc_429.value.status_code in (502, 503)

    with pytest.raises(UpstreamAuthError) as exc_502:
        await verify_github_access_token(
            "gho_good",
            github_org="my-asso",
            transport=make_transport("bob", {"niveau-2": (502, {"message": "bad gateway"})}),
        )
    assert exc_502.value.status_code == 502


# ---------------------------------------------------------------------------
# 4. End-to-end HTTP /mcp, /healthz, /oauth/*, concurrency & audit log tests
# ---------------------------------------------------------------------------


def _build_mock_github_transport(team_by_token: dict[str, tuple[str, str | None]]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/login/oauth/access_token":
            return httpx.Response(200, json={"access_token": "gho_from_code"})
        auth = request.headers.get("Authorization", "")
        token = auth.removeprefix("Bearer ").strip()
        if token not in team_by_token:
            return httpx.Response(401, json={"message": "Bad credentials"})
        login, team_slug = team_by_token[token]
        if request.url.path == "/user":
            return httpx.Response(200, json={"login": login})
        if team_slug and request.url.path == f"/orgs/asso-test/teams/{team_slug}/memberships/{login}":
            return httpx.Response(200, json={"state": "active"})
        return httpx.Response(404, json={"message": "Not Found"})

    return httpx.MockTransport(handler)


@pytest.mark.asyncio
async def test_http_mcp_auth_oauth_anti_leak_and_audit(brain_db: Path, tmp_path: Path) -> None:
    audit_path = tmp_path / "audit.jsonl"
    jwt_secret = "integration-test-jwt-secret-minimum-32-bytes!"
    static_json = json.dumps(
        {
            "tok_n1_secret": {"user": "alumni-n1", "level": 1},
            "tok_n3_secret": {"user": "exec-n3", "level": 3},
        }
    )
    team_state: dict[str, tuple[str, str | None]] = {
        "gho_leader": ("leader-user", "niveau-2"),
        "gho_from_code": ("oauth-user", "niveau-1"),
        "gho_removed": ("ex-member", None),
    }

    config = GatewayConfig(
        db_dir=brain_db,
        audit_log=audit_path,
        jwt_secret=jwt_secret,
        static_tokens_json=static_json,
        github_org="asso-test",
        github_client_id="gh_client_id",
        github_client_secret="gh_client_secret",
        github_transport=_build_mock_github_transport(team_state),
    )
    app = create_http_app(config)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://brain.asso.example",
        ) as client,
    ):
            # 1. /healthz works unauthenticated even with reverse-proxy Host header
            hz = await client.get("/healthz")
            assert hz.status_code == 200
            assert hz.json()["status"] == "ok"

            # 2. /mcp rejects missing token -> 401
            unauth = await client.post(
                "/mcp",
                headers={"Accept": "application/json, text/event-stream"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            )
            assert unauth.status_code == 401
            assert "Bearer" in unauth.headers.get("WWW-Authenticate", "")

            # 3. /mcp rejects expired JWT (>1h) -> 401
            past_now = int(time.time()) - 4000
            expired_jwt, _ = issue_session_token("alumni-n1", 1, secret=jwt_secret, now=past_now)
            expired_resp = await client.post(
                "/mcp",
                headers={
                    "Authorization": f"Bearer {expired_jwt}",
                    "Accept": "application/json, text/event-stream",
                },
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            )
            assert expired_resp.status_code == 401

            # 4. /oauth/token exchanges GitHub token (niveau-2 -> level 2) for 1h JWT
            tok_resp = await client.post("/oauth/token", json={"github_token": "gho_leader"})
            assert tok_resp.status_code == 200
            tok_data = tok_resp.json()
            assert tok_data["level"] == 2
            assert tok_data["expires_in"] == 3600
            leader_jwt = tok_data["access_token"]

            # Removed member -> 403; invalid GitHub token -> 401; form-encoded exchange -> 200
            denied_resp = await client.post("/oauth/token", json={"github_token": "gho_removed"})
            assert denied_resp.status_code == 403

            invalid_gh = await client.post("/oauth/token", json={"github_token": "gho_nonexistent"})
            assert invalid_gh.status_code == 401

            form_tok = await client.post("/oauth/token", data={"github_token": "gho_leader"})
            assert form_tok.status_code == 200
            assert form_tok.json()["level"] == 2

            # 5. Browser OAuth login redirect + HttpOnly/SameSite/Secure cookie + callback CSRF binding
            login_resp = await client.get("/oauth/github/login", follow_redirects=False)
            assert login_resp.status_code == 302
            set_cookie_hdr = login_resp.headers.get("set-cookie", "")
            assert "brain_oauth_nonce=" in set_cookie_hdr
            assert "HttpOnly" in set_cookie_hdr
            assert "SameSite=lax" in set_cookie_hdr or "SameSite=Lax" in set_cookie_hdr
            assert "Secure" in set_cookie_hdr
            assert "Path=/oauth" in set_cookie_hdr

            parsed_loc = urlparse(login_resp.headers["location"])
            query_params = parse_qs(parsed_loc.query)
            state = query_params["state"][0]
            assert verify_oauth_state(state, secret=jwt_secret)

            # Missing or mismatched CSRF cookie must fail closed with 400
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="https://brain.asso.example",
            ) as fresh_client:
                no_cookie_cb = await fresh_client.get(
                    "/oauth/github/callback",
                    params={"code": "abc", "state": state},
                )
                assert no_cookie_cb.status_code == 400
                fresh_client.cookies.set("brain_oauth_nonce", "wrong-nonce", path="/oauth")
                bad_cookie_cb = await fresh_client.get(
                    "/oauth/github/callback",
                    params={"code": "abc", "state": state},
                )
                assert bad_cookie_cb.status_code == 400

            # Valid cookie persisted on client from /oauth/github/login succeeds and deletes cookie
            cb_resp = await client.get(
                "/oauth/github/callback",
                params={"code": "abc", "state": state},
            )
            assert cb_resp.status_code == 200
            assert cb_resp.json()["level"] == 1
            assert "Max-Age=0" in cb_resp.headers.get("set-cookie", "")

            # 6. MCP tools/call with N1 token vs N3 token
            n1_search = await client.post(
                "/mcp",
                headers={
                    "Authorization": "Bearer tok_n1_secret",
                    "Accept": "application/json, text/event-stream",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {"name": "chercher", "arguments": {"requete": "3000"}},
                },
            )
            assert n1_search.status_code == 200
            n1_search_sc = n1_search.json()["result"]["structuredContent"]
            assert n1_search_sc["total"] == 0

            n3_search = await client.post(
                "/mcp",
                headers={
                    "Authorization": "Bearer tok_n3_secret",
                    "Accept": "application/json, text/event-stream",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "tools/call",
                    "params": {"name": "chercher", "arguments": {"requete": "3000"}},
                },
            )
            assert n3_search.status_code == 200
            n3_search_sc = n3_search.json()["result"]["structuredContent"]
            assert n3_search_sc["resultats"][0]["id"] == "contribution/acme-gala-2027"

            # N2 via exchanged 1h JWT sees N1+N2, never N3
            n2_ctx = await client.post(
                "/mcp",
                headers={
                    "Authorization": f"Bearer {leader_jwt}",
                    "Accept": "application/json, text/event-stream",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 12,
                    "method": "tools/call",
                    "params": {"name": "contexte", "arguments": {"entite": "evenement/gala-annuel-2027"}},
                },
            )
            assert n2_ctx.status_code == 200
            n2_ctx_sc = n2_ctx.json()["result"]["structuredContent"]
            assert n2_ctx_sc["niveaux_fusionnes"] == [1, 2]
            assert "budget" not in n2_ctx_sc["frontmatter"]

            # N1 lire on N3-only entity -> not_found
            n1_lire = await client.post(
                "/mcp",
                headers={
                    "Authorization": "Bearer tok_n1_secret",
                    "Accept": "application/json, text/event-stream",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 13,
                    "method": "tools/call",
                    "params": {"name": "lire", "arguments": {"id": "contribution/acme-gala-2027"}},
                },
            )
            assert n1_lire.json()["result"]["structuredContent"]["statut"] == "not_found"

            # 7. Concurrent N1 and N3 requests share zero ContextVar state
            async def call_ctx(token: str) -> dict[str, object]:
                resp = await client.post(
                    "/mcp",
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Accept": "application/json, text/event-stream",
                    },
                    json={
                        "jsonrpc": "2.0",
                        "id": 20,
                        "method": "tools/call",
                        "params": {"name": "contexte", "arguments": {"entite": "evenement/gala-annuel-2027"}},
                    },
                )
                return resp.json()["result"]["structuredContent"]

            results = await asyncio.gather(
                call_ctx("tok_n1_secret"),
                call_ctx("tok_n3_secret"),
                call_ctx("tok_n1_secret"),
                call_ctx("tok_n3_secret"),
            )
            assert [r["niveau_acces"] for r in results] == [1, 3, 1, 3]
            assert results[0]["niveaux_fusionnes"] == [1]
            assert results[1]["niveaux_fusionnes"] == [1, 2, 3]

            # 8. Real MCP SDK StreamableHTTP ClientSession (initialize + read_resource + call_tool)
            async with (
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="https://brain.asso.example",
                    headers={"Authorization": "Bearer tok_n1_secret"},
                ) as sdk_http,
                streamable_http_client(
                    "https://brain.asso.example/mcp",
                    http_client=sdk_http,
                    terminate_on_close=False,
                ) as (read_stream, write_stream),
                ClientSession(read_stream, write_stream) as session,
            ):
                await session.initialize()
                tools_resp = await session.list_tools()
                assert {t.name for t in tools_resp.tools} == {
                    "chercher",
                    "contexte",
                    "chronologie",
                    "lire",
                }
                idx_res = await session.read_resource("brain://index")
                idx_text = idx_res.contents[0].text
                assert "Niveau <= 1" in idx_text
                assert "3 000" not in idx_text

    # 9. Verify audit log records (JSONL, complete, zero secret leaks)
    raw_audit = audit_path.read_text(encoding="utf-8")
    assert "tok_n1_secret" not in raw_audit
    assert "tok_n3_secret" not in raw_audit
    assert leader_jwt not in raw_audit
    assert jwt_secret not in raw_audit

    entries = [json.loads(line) for line in raw_audit.splitlines() if line.strip()]
    actions = {(e["user"], e["level"], e["action"], e["status"]) for e in entries}
    assert ("alumni-n1", 1, "chercher", "not_found") in actions
    assert ("exec-n3", 3, "chercher", "ok") in actions
    assert ("leader-user", 2, "contexte", "ok") in actions
    assert ("alumni-n1", 1, "lire", "not_found") in actions
    assert ("alumni-n1", 1, "index", "ok") in actions


def test_audit_logger_standalone(tmp_path: Path) -> None:
    log_file = tmp_path / "logs" / "audit.jsonl"
    logger = AuditLogger(log_file)
    logger.log_access(
        user="alice",
        level=2,
        action="contexte",
        target="evenement/gala-annuel-2027",
        status="ok",
    )
    lines = log_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert set(rec.keys()) == {"timestamp", "user", "level", "action", "target", "status"}
    assert rec["user"] == "alice"
    assert rec["level"] == 2
    assert rec["action"] == "contexte"


def test_cli_parser_and_stdio_principal(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    parser = build_parser()
    args_http = parser.parse_args(
        ["serve", "--transport", "http", "--host", "127.0.0.1", "--port", "9000", "--db-dir", str(tmp_path)]
    )
    assert args_http.transport == "http"
    assert args_http.port == 9000

    args_stdio = parser.parse_args(
        ["serve", "--transport", "stdio", "--level", "2", "--db-dir", str(tmp_path)]
    )
    assert args_stdio.transport == "stdio"
    assert args_stdio.level == 2

    monkeypatch.delenv("BRAIN_STDIO_LEVEL", raising=False)
    monkeypatch.delenv("BRAIN_STDIO_USER", raising=False)
    with pytest.raises(PermissionError):
        resolve_stdio_principal()

    p = resolve_stdio_principal(level=1)
    assert (p.user, p.level, p.auth_source) == ("local-dev", 1, "stdio")

    # Missing level in CLI stdio mode exits cleanly with status 2
    assert cli_main(["serve", "--transport", "stdio", "--db-dir", str(tmp_path)]) == 2


@pytest.mark.asyncio
async def test_stdio_mcp_server_and_index_fallback(tmp_path: Path) -> None:
    db_dir = tmp_path / "fallback_db"
    db_dir.mkdir()
    conn = sqlite3.connect(db_dir / "n1.db")
    conn.executescript(SQLITE_DDL)
    _insert_entity(
        conn,
        entity_id="projet/site-web",
        entity_type="projet",
        niveau=1,
        date="2027-04-01",
        title="Refonte site web",
        resume="Refonte du site vitrine.",
        frontmatter={"id": "projet/site-web", "type": "projet", "niveau": 1},
        body_md="Détails publics.",
        source_path="projets/site-web.md",
    )
    conn.commit()
    conn.close()

    audit_file = tmp_path / "stdio_audit.jsonl"
    principal = resolve_stdio_principal(user="dev-cli", level=1)
    srv = create_mcp_server(db_dir=db_dir, audit_log=audit_file, default_principal=principal)

    idx_contents = await srv.read_resource("brain://index")
    assert "projet/site-web" in idx_contents[0].content

    res = await srv.call_tool("chercher", {"requete": "site"})
    payload = json.loads(res.content[0].text)
    assert payload["resultats"][0]["id"] == "projet/site-web"

    audit_lines = [json.loads(line) for line in audit_file.read_text(encoding="utf-8").splitlines()]
    assert [(a["user"], a["level"], a["action"]) for a in audit_lines] == [
        ("dev-cli", 1, "index"),
        ("dev-cli", 1, "chercher"),
    ]


@pytest.mark.asyncio
async def test_oauth_returns_503_when_unconfigured(brain_db: Path) -> None:
    app = create_http_app(GatewayConfig(db_dir=brain_db))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://localhost",
        ) as client,
    ):
        r1 = await client.post("/oauth/token", json={"github_token": "x"})
        assert r1.status_code == 503
        r2 = await client.get("/oauth/github/login")
        assert r2.status_code == 503


@pytest.mark.asyncio
async def test_auth_mode_enforcement_transport_security_and_log_level(
    monkeypatch: pytest.MonkeyPatch,
    brain_db: Path,
) -> None:
    jwt_secret = "auth-mode-test-jwt-secret-at-least-32-bytes!"

    # 1. Default AUTH_MODE resolution in GatewayConfig.from_env()
    monkeypatch.delenv("AUTH_MODE", raising=False)
    monkeypatch.delenv("BRAIN_STATIC_TOKENS_JSON", raising=False)
    cfg_default = GatewayConfig.from_env(db_dir=brain_db)
    assert cfg_default.auth_mode == "github"

    monkeypatch.setenv("BRAIN_STATIC_TOKENS_JSON", '{"tok1": {"sub": "u1", "level": 1}}')
    cfg_hybrid = GatewayConfig.from_env(db_dir=brain_db)
    assert cfg_hybrid.auth_mode == "hybrid"

    # 2. AUTH_MODE=github with non-empty BRAIN_STATIC_TOKENS_JSON fails closed at startup
    monkeypatch.setenv("AUTH_MODE", "github")
    with pytest.raises(ValueError, match="AUTH_MODE=github"):
        GatewayConfig.from_env(db_dir=brain_db)
    with pytest.raises(ValueError, match="AUTH_MODE=github"):
        GatewayConfig(
            db_dir=brain_db,
            auth_mode="github",
            static_tokens_json='{"tok1": {"user": "u1", "level": 1}}',
        )

    # 3. Weak or CHANGE_ME JWT secret rejected at startup in github/hybrid modes
    for weak in ("too-short", "CHANGE_ME_please_replace_32_bytes_secret"):
        with pytest.raises(ValueError):
            GatewayConfig(db_dir=brain_db, auth_mode="github", jwt_secret=weak)

    # 4. AUTH_MODE=static accepts static tokens and disables OAuth endpoints (503)
    static_app = create_http_app(
        GatewayConfig(
            db_dir=brain_db,
            auth_mode="static",
            static_tokens_json='{"tok_static": {"sub": "static-user", "level": 1}}',
            github_org="asso-test",
            github_client_id="cid",
            github_client_secret="csec",
            jwt_secret=jwt_secret,
        )
    )
    async with (
        static_app.router.lifespan_context(static_app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=static_app),
            base_url="https://brain.asso.example",
        ) as client,
    ):
        assert (await client.post("/oauth/token", json={"github_token": "x"})).status_code == 503
        assert (await client.get("/oauth/github/login")).status_code == 503
        mcp_ok = await client.post(
            "/mcp",
            headers={
                "Authorization": "Bearer tok_static",
                "Accept": "application/json, text/event-stream",
            },
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert mcp_ok.status_code == 200
        # JWTs are ignored in static mode
        signed_tok, _ = issue_session_token("alice", 1, secret=jwt_secret)
        mcp_jwt = await client.post(
            "/mcp",
            headers={
                "Authorization": f"Bearer {signed_tok}",
                "Accept": "application/json, text/event-stream",
            },
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        assert mcp_jwt.status_code == 401

    # 5. Transport security expands bare host -> host + host:* and derives default origins
    ts_auto = _build_transport_security(("brain.asso.example", "localhost:8000"))
    assert ts_auto.enable_dns_rebinding_protection is True
    assert "brain.asso.example" in ts_auto.allowed_hosts
    assert "brain.asso.example:*" in ts_auto.allowed_hosts
    assert "localhost:8000" in ts_auto.allowed_hosts
    assert "https://brain.asso.example" in ts_auto.allowed_origins
    assert "http://brain.asso.example:*" in ts_auto.allowed_origins

    ts_explicit = _build_transport_security(
        ("brain.asso.example",),
        ("https://custom.asso.example",),
    )
    assert ts_explicit.allowed_origins == ["https://custom.asso.example"]

    # BRAIN_PUBLIC_URL used as redirect_uri fallback in /oauth/github/login
    monkeypatch.setenv("AUTH_MODE", "github")
    monkeypatch.delenv("BRAIN_STATIC_TOKENS_JSON", raising=False)
    monkeypatch.setenv("BRAIN_PUBLIC_URL", "https://public.asso.fr/")
    monkeypatch.setenv("BRAIN_ALLOWED_HOSTS", "public.asso.fr")
    monkeypatch.setenv("BRAIN_JWT_SECRET", jwt_secret)
    monkeypatch.setenv("GITHUB_CLIENT_ID", "cid")
    cfg_pub = GatewayConfig.from_env(db_dir=brain_db)
    pub_app = create_http_app(cfg_pub)
    async with (
        pub_app.router.lifespan_context(pub_app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=pub_app),
            base_url="http://public.asso.fr:8080",
        ) as pub_client,
    ):
        redir = await pub_client.get("/oauth/github/login", follow_redirects=False)
        assert redir.status_code == 302
        redir_qs = parse_qs(urlparse(redir.headers["location"]).query)
        assert redir_qs["redirect_uri"] == ["https://public.asso.fr/oauth/github/callback"]
        assert "Secure" in redir.headers.get("set-cookie", "")
        # Host:port and Origin accepted by TransportSecurityMiddleware without 421/403
        valid_jwt, _ = issue_session_token("alice", 1, secret=jwt_secret)
        mcp_valid_origin = await pub_client.post(
            "/mcp",
            headers={
                "Authorization": f"Bearer {valid_jwt}",
                "Host": "public.asso.fr:8080",
                "Origin": "https://public.asso.fr",
                "Accept": "application/json, text/event-stream",
            },
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert mcp_valid_origin.status_code == 200
        mcp_bad_host = await pub_client.post(
            "/mcp",
            headers={
                "Authorization": f"Bearer {valid_jwt}",
                "Host": "evil.attacker.example",
                "Accept": "application/json, text/event-stream",
            },
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        assert mcp_bad_host.status_code == 421
        mcp_bad_origin = await pub_client.post(
            "/mcp",
            headers={
                "Authorization": f"Bearer {valid_jwt}",
                "Host": "public.asso.fr:8080",
                "Origin": "https://evil.attacker.example",
                "Accept": "application/json, text/event-stream",
            },
            json={"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
        )
        assert mcp_bad_origin.status_code == 403

    # 6. LOG_LEVEL resolution in CLI
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    assert resolve_log_level() == "debug"
    with pytest.raises(ValueError):
        resolve_log_level("verbose")

