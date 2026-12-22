"""Integration tests for V1 (proposer MCP tool, magic-link auth) and V2 (FactSplitter, hybrid RRF)."""

from __future__ import annotations

import email
import email.policy
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

# Ensure repository root is importable even if .venv's editable .pth is skipped.
_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import httpx
import pytest
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from contacts.store import ContactRecord, ContactsVault
from gateway.facets import chercher
from gateway.server import GatewayConfig, create_http_app
from indexer.builder import rebuild_all
from indexer.embeddings import LocalHashedNGramEmbeddingProvider

REPO_ROOT = Path(__file__).resolve().parent.parent
TESTDATA_DIR = REPO_ROOT / "testdata"


class _MinimalSMTPServer:
    """In-process RFC 5321 SMTP capture server for magic-link and notification tests."""

    def __init__(self) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self._sock.settimeout(0.2)
        self.host, self.port = self._sock.getsockname()
        self.messages: list[dict[str, Any]] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2.0)
        self._sock.close()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with conn:
                self._handle_client(conn)

    def _handle_client(self, conn: socket.socket) -> None:
        conn.settimeout(2.0)
        reader = conn.makefile("rb")
        try:
            conn.sendall(b"220 local.mailpit ESMTP ready\r\n")
            mail_from = ""
            rcpt_to: list[str] = []
            while True:
                raw_line = reader.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                upper = line.upper()
                if upper.startswith(("EHLO", "HELO")):
                    conn.sendall(b"250-local.mailpit\r\n250 8BITMIME\r\n")
                elif upper.startswith("MAIL FROM:"):
                    mail_from = line[10:].strip()
                    conn.sendall(b"250 OK\r\n")
                elif upper.startswith("RCPT TO:"):
                    rcpt_to.append(line[8:].strip())
                    conn.sendall(b"250 OK\r\n")
                elif upper == "DATA":
                    conn.sendall(b"354 End data with <CR><LF>.<CR><LF>\r\n")
                    data_lines: list[bytes] = []
                    while True:
                        chunk = reader.readline()
                        if not chunk or chunk in (b".\r\n", b".\n"):
                            break
                        if chunk.startswith(b".."):
                            chunk = chunk[1:]
                        data_lines.append(chunk)
                    raw_msg = b"".join(data_lines)
                    parsed = email.message_from_bytes(raw_msg, policy=email.policy.default)
                    self.messages.append(
                        {
                            "mail_from": mail_from,
                            "rcpt_to": list(rcpt_to),
                            "raw": raw_msg,
                            "message": parsed,
                        }
                    )
                    rcpt_to = []
                    conn.sendall(b"250 Queued\r\n")
                elif upper == "QUIT":
                    conn.sendall(b"221 Bye\r\n")
                    break
                else:
                    conn.sendall(b"250 OK\r\n")
        finally:
            reader.close()


@contextmanager
def _local_smtp_server() -> Iterator[_MinimalSMTPServer]:
    server = _MinimalSMTPServer()
    server.start()
    try:
        yield server
    finally:
        server.stop()


def _extract_plain_text(msg: email.message.EmailMessage) -> str:
    if msg.is_multipart():
        parts = [
            str(part.get_content())
            for part in msg.walk()
            if part.get_content_type() == "text/plain"
        ]
        return "\n".join(parts)
    return str(msg.get_content())


def _git(repo_dir: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(repo_dir), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


@pytest.fixture()
def embedded_db_dir(tmp_path: Path) -> Path:
    db_dir = tmp_path / "db"
    rebuild_all(
        {
            1: TESTDATA_DIR / "n1",
            2: TESTDATA_DIR / "n2",
            3: TESTDATA_DIR / "n3",
        },
        db_dir,
        embedding_provider=LocalHashedNGramEmbeddingProvider(dim=256),
    )
    return db_dir


# ---------------------------------------------------------------------------
# 1. V2 Hybrid Search (FTS5 + Vector Cosine RRF)
# ---------------------------------------------------------------------------


def test_hybrid_rrf_semantic_recall_and_level_isolation(embedded_db_dir: Path) -> None:
    # Verify exact FTS5 query has zero hits for "financements partenaires" across all levels.
    for lvl in (1, 2, 3):
        conn = sqlite3.connect(embedded_db_dir / f"n{lvl}.db")
        try:
            fts_count = conn.execute(
                'SELECT COUNT(*) FROM entities_fts WHERE entities_fts MATCH \'"financements" "partenaires"\''
            ).fetchone()[0]
            assert fts_count == 0
        finally:
            conn.close()

    # Level 1 sees only N1 semantic matches (even when n2.db & n3.db are chmod 000).
    n2_path = embedded_db_dir / "n2.db"
    n3_path = embedded_db_dir / "n3.db"
    os.chmod(n2_path, 0o000)
    os.chmod(n3_path, 0o000)
    try:
        res_n1 = chercher(embedded_db_dir, 1, "financements partenaires")
        ids_n1 = {hit["id"] for hit in res_n1["resultats"]}
        assert "organisation/acme-corp" in ids_n1
        assert "contribution/acme-gala-2027" not in ids_n1
        assert "decision/2026-12-16-partenariats-pole" not in ids_n1
        serialized_n1 = json.dumps(res_n1, ensure_ascii=False)
        assert "3 000" not in serialized_n1
        assert "3000" not in serialized_n1

        # "logistique repas" must return 0 hits at Level 1.
        log_n1 = chercher(embedded_db_dir, 1, "logistique repas")
        assert log_n1["total"] == 0
    finally:
        os.chmod(n2_path, 0o644)
        os.chmod(n3_path, 0o644)

    # Level 2 discovers N2 semantic hits for "logistique repas" with zero N3 leaks.
    log_n2 = chercher(embedded_db_dir, 2, "logistique repas")
    ids_log_n2 = {hit["id"] for hit in log_n2["resultats"]}
    assert "evenement/gala-annuel-2027" in ids_log_n2
    assert "contribution/acme-gala-2027" not in ids_log_n2

    res_n2 = chercher(embedded_db_dir, 2, "financements partenaires")
    ids_n2 = {hit["id"] for hit in res_n2["resultats"]}
    assert "personne/alex-martin" in ids_n2
    assert "contribution/acme-gala-2027" not in ids_n2
    assert "decision/2026-12-16-partenariats-pole" not in ids_n2

    # Level 3 discovers N3 semantic matches as well.
    res_n3 = chercher(embedded_db_dir, 3, "financements partenaires")
    ids_n3 = {hit["id"] for hit in res_n3["resultats"]}
    assert "decision/2026-12-16-partenariats-pole" in ids_n3
    assert "contribution/acme-gala-2027" in ids_n3
    assert "organisation/acme-corp" in ids_n3


def test_hybrid_rrf_embeds_once_and_falls_back_on_external_error(
    embedded_db_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    class _CountingProvider(LocalHashedNGramEmbeddingProvider):
        def embed_texts(self, texts: Any) -> list[list[float]]:
            batch = list(texts)
            calls.append(batch)
            return super().embed_texts(batch)

    monkeypatch.setattr(
        "gateway.facets.get_embedding_provider_from_env",
        lambda: _CountingProvider(dim=256),
    )
    res = chercher(embedded_db_dir, 3, "gala")
    assert res["statut"] == "ok"
    assert res["total"] >= 2
    top_two = {h["id"] for h in res["resultats"][:2]}
    assert {"evenement/gala-annuel-2027", "contribution/acme-gala-2027"} == top_two
    # Across all 3 authorized SQLite DBs (n1, n2, n3), the query is embedded strictly once.
    assert calls == [["gala"]]

    # Simulate external embedding API failure -> FTS5 search still succeeds cleanly.
    class _FailingProvider:
        model_name = "local-hashed-ngram-v1-256"
        dim = 256

        def embed_texts(self, texts: Any) -> list[list[float]]:
            raise httpx.ConnectError("Embedding API unreachable")

    monkeypatch.setattr("gateway.facets.get_embedding_provider_from_env", _FailingProvider)
    fallback_res = chercher(embedded_db_dir, 3, "3 000")
    assert fallback_res["statut"] == "ok"
    assert any(h["id"] == "contribution/acme-gala-2027" for h in fallback_res["resultats"])

    # Also simulate mismatched external embedding model failing on open -> still falls back to FTS5.
    class _RemoteFailingProvider:
        model_name = "text-embedding-3-small"
        dim = 1536

        def embed_texts(self, texts: Any) -> list[list[float]]:
            raise httpx.TimeoutException("Timed out")

    monkeypatch.setattr("gateway.facets.get_embedding_provider_from_env", _RemoteFailingProvider)
    fallback_res2 = chercher(embedded_db_dir, 1, "acme")
    assert fallback_res2["statut"] == "ok"
    assert any(h["id"] == "organisation/acme-corp" for h in fallback_res2["resultats"])


# ---------------------------------------------------------------------------
# 2. V1 + V2 MCP Tool `proposer` over Streamable HTTP /mcp
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mcp_proposer_structured_auto_split_and_rgpd_rejection(
    embedded_db_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    staging_dir = tmp_path / "staging"
    audit_path = tmp_path / "audit.jsonl"
    static_tokens = json.dumps(
        {
            "tok_member_n1": {"user": "camille-durand", "level": 1},
            "tok_exec_n3": {"user": "exec-user", "level": 3},
        }
    )

    with _local_smtp_server() as smtp:
        monkeypatch.setenv("SMTP_HOST", smtp.host)
        monkeypatch.setenv("SMTP_PORT", str(smtp.port))
        monkeypatch.setenv("EMAIL_FROM", "brain@asso.local")

        config = GatewayConfig(
            db_dir=embedded_db_dir,
            audit_log=audit_path,
            auth_mode="static",
            static_tokens_json=static_tokens,
            proposer_backend="local_git",
            staging_dir=staging_dir,
            validator_emails={
                1: ["val-n1@asso.local"],
                2: ["val-n2@asso.local"],
                3: ["val-n3@asso.local"],
            },
        )
        app = create_http_app(config)

        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="https://brain.asso.example",
                headers={"Authorization": "Bearer tok_member_n1"},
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
            assert "proposer" in {t.name for t in tools_resp.tools}

            # 1. Structured N1 note -> opens local Git PR in brain-n1, main untouched!
            structured_note = (
                "---\n"
                "id: note/annonce-rentree-2027\n"
                "type: note\n"
                "niveau: 1\n"
                "titre: Annonce rentrée 2027\n"
                "date: 2027-09-01\n"
                "resume: Annonce publique de la rentrée associative prévue le 1er septembre 2027.\n"
                "---\n\n"
                "Bienvenue à tous les membres pour la nouvelle saison.\n"
            )
            r1 = await session.call_tool("proposer", {"type": "note", "contenu": structured_note})
            p1 = json.loads(r1.content[0].text)
            assert p1["statut"] == "propose"
            assert p1["accepted"] is True
            assert len(p1["prs"]) == 1
            pr1 = p1["prs"][0]
            assert pr1["level"] == 1
            assert pr1["repo_name"] == "brain-n1"
            assert pr1["status"] == "open"

            repo_n1 = staging_dir / "brain-n1"
            assert _git(repo_n1, "branch", "--show-current") == "main"
            assert not (repo_n1 / pr1["target_path"]).exists()
            assert pr1["branch"] in _git(repo_n1, "branch", "--list", pr1["branch"])

            # 2. Raw unstructured text with type="auto" containing N1 event + 3 000 € contribution
            raw_text = (
                "Le forum alumni 2027 aura lieu le 2027-06-15 à Paris.\n"
                "Le partenaire [[organisation/acme-corp]] verse une contribution de 3 000 € "
                "pour le forum alumni 2027.\n"
            )
            r2 = await session.call_tool("proposer", {"type": "auto", "contenu": raw_text})
            p2 = json.loads(r2.content[0].text)
            assert p2["statut"] == "propose"
            assert p2["accepted"] is True
            levels = sorted(pr["level"] for pr in p2["prs"])
            assert levels == [1, 3]
            pr_n1 = next(pr for pr in p2["prs"] if pr["level"] == 1)
            pr_n3 = next(pr for pr in p2["prs"] if pr["level"] == 3)
            assert pr_n1["entity_type"] == "evenement"
            assert pr_n3["entity_type"] == "contribution"

            # Verify N1 branch file contains zero financial leak and main stays untouched in both repos.
            n1_blob = _git(repo_n1, "show", f"{pr_n1['branch']}:{pr_n1['target_path']}")
            assert "3 000" not in n1_blob
            assert "3000" not in n1_blob
            assert "€" not in n1_blob

            repo_n3 = staging_dir / "brain-n3"
            assert _git(repo_n3, "branch", "--show-current") == "main"
            assert not (repo_n3 / pr_n3["target_path"]).exists()
            n3_blob = _git(repo_n3, "show", f"{pr_n3['branch']}:{pr_n3['target_path']}")
            assert "3000" in n3_blob

            # Verify validator email for N3 redacted the 3 000 € amount!
            n3_emails = [
                m
                for m in smtp.messages
                if any("val-n3@asso.local" in addr for addr in m["rcpt_to"])
            ]
            assert len(n3_emails) == 1
            n3_subject = str(n3_emails[0]["message"]["Subject"])
            n3_body = _extract_plain_text(n3_emails[0]["message"])
            assert "3 000" not in n3_subject
            assert "3000" not in n3_subject
            assert "3 000" not in n3_body
            assert "3000" not in n3_body

            # 3. RGPD personal phone rejection (both auto/PIIBlockedError and structured note)
            branches_n1_before = _git(repo_n1, "branch", "--list")
            branches_n3_before = _git(repo_n3, "branch", "--list")

            r3 = await session.call_tool(
                "proposer",
                {
                    "type": "auto",
                    "contenu": "Point organisation le 2027-07-01, joindre Camille au 06 12 34 56 78.",
                },
            )
            p3 = json.loads(r3.content[0].text)
            assert p3["statut"] == "rejete"
            assert "erreur" in p3
            assert _git(repo_n1, "branch", "--list") == branches_n1_before
            assert _git(repo_n3, "branch", "--list") == branches_n3_before

            # Session stays completely functional after rejection.
            r4 = await session.call_tool("chercher", {"requete": "acme"})
            p4 = json.loads(r4.content[0].text)
            assert p4["statut"] == "ok"
            assert p4["total"] >= 1

    # Verify audit entries logged without leaking phone number or static token.
    raw_audit = audit_path.read_text(encoding="utf-8")
    assert "06 12 34 56 78" not in raw_audit
    assert "tok_member_n1" not in raw_audit
    entries = [json.loads(line) for line in raw_audit.splitlines() if line.strip()]
    proposer_entries = [
        (e["user"], e["level"], e["action"], e["target"], e["status"])
        for e in entries
        if e["action"] == "proposer"
    ]
    assert ("camille-durand", 1, "proposer", "note", "ok") in proposer_entries
    assert ("camille-durand", 1, "proposer", "auto", "ok") in proposer_entries
    assert ("camille-durand", 1, "proposer", "auto", "rejected") in proposer_entries


def test_gateway_config_from_env_v1_v2(
    embedded_db_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AUTH_MODE", "static")
    monkeypatch.setenv("BRAIN_STATIC_TOKENS_JSON", '{"tok": {"user": "u1", "level": 1}}')
    monkeypatch.setenv("PROPOSER_BACKEND", "github")
    monkeypatch.setenv("BRAIN_STAGING_DIR", "/tmp/brain-staging")
    monkeypatch.setenv("GITHUB_WRITE_TOKEN", "ghp_write_secret")
    monkeypatch.setenv("REPO_N1_NAME", "custom-n1")
    monkeypatch.setenv("REPO_N2_NAME", "custom-n2")
    monkeypatch.setenv("REPO_N3_NAME", "custom-n3")
    monkeypatch.setenv("VALIDATOR_EMAILS_N1", "a@asso.local, b@asso.local")
    monkeypatch.setenv("VALIDATOR_EMAILS_N3", "exec@asso.local")
    monkeypatch.setenv("BRAIN_CONTACTS_DB", "/tmp/contacts.db")
    monkeypatch.setenv("BRAIN_CONTACTS_MASTER_KEY", "k" * 40)
    monkeypatch.setenv("MAGIC_LINK_TTL_SECONDS", "600")
    monkeypatch.setenv("BRAIN_ALLOWED_EMAIL_DOMAINS", "asso.org, alumni.asso.org")

    cfg = GatewayConfig.from_env(db_dir=embedded_db_dir)
    assert cfg.proposer_backend == "github"
    assert cfg.staging_dir == Path("/tmp/brain-staging")
    assert cfg.github_write_token == "ghp_write_secret"
    assert cfg.repo_names == {1: "custom-n1", 2: "custom-n2", 3: "custom-n3"}
    assert cfg.validator_emails == {
        1: ["a@asso.local", "b@asso.local"],
        2: [],
        3: ["exec@asso.local"],
    }
    assert cfg.contacts_db_path == Path("/tmp/contacts.db")
    assert cfg.contacts_master_key == "k" * 40
    assert cfg.magic_link_ttl_seconds == 600
    assert cfg.allowed_email_domains == ("asso.org", "alumni.asso.org")

    with pytest.raises(ValueError, match="PROPOSER_BACKEND"):
        GatewayConfig(db_dir=embedded_db_dir, proposer_backend="svn")
    with pytest.raises(ValueError, match="magic_link_ttl_seconds"):
        GatewayConfig(db_dir=embedded_db_dir, magic_link_ttl_seconds=0)


# ---------------------------------------------------------------------------
# 3. V1 Magic-Link Auth Endpoints (strictly capped at Level 1, single-use)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_magic_link_auth_uniform_202_capped_level1_and_single_use(
    embedded_db_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    contacts_db = tmp_path / "contacts.db"
    master_key = "contacts-vault-master-key-minimum-32-bytes!"
    jwt_secret = "magic-link-jwt-signing-secret-32-bytes-min!"
    audit_path = tmp_path / "audit.jsonl"

    vault = ContactsVault(contacts_db, master_key)
    vault.upsert(
        ContactRecord(
            person_id="personne/president-exec",
            level=3,  # Level-3 contact MUST still be capped at Level 1 via magic link!
            email="president@asso.example",
            full_name="Présidente Exécutive",
        )
    )
    vault.close()

    # 1. Unconfigured magic link endpoints return 503.
    unconf_app = create_http_app(GatewayConfig(db_dir=embedded_db_dir, auth_mode="hybrid"))
    async with (
        unconf_app.router.lifespan_context(unconf_app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=unconf_app),
            base_url="https://brain.asso.example",
        ) as client,
    ):
        assert (
            await client.post("/oauth/magic-link/request", json={"email": "x@y.fr"})
        ).status_code == 503
        assert (await client.get("/oauth/magic-link/verify", params={"token": "x"})).status_code == 503

    # 2. AUTH_MODE=static disables magic link endpoints with 503 even when contacts DB is set.
    static_app = create_http_app(
        GatewayConfig(
            db_dir=embedded_db_dir,
            auth_mode="static",
            static_tokens_json='{"tok_s": {"user": "u", "level": 1}}',
            jwt_secret=jwt_secret,
            contacts_db_path=contacts_db,
            contacts_master_key=master_key,
        )
    )
    async with (
        static_app.router.lifespan_context(static_app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=static_app),
            base_url="https://brain.asso.example",
        ) as client,
    ):
        assert (
            await client.post("/oauth/magic-link/request", json={"email": "president@asso.example"})
        ).status_code == 503

    # 3. Full magic-link flow over SMTP with unknown email, Level-3 contact, replay & /mcp check.
    with _local_smtp_server() as smtp:
        monkeypatch.setenv("SMTP_HOST", smtp.host)
        monkeypatch.setenv("SMTP_PORT", str(smtp.port))
        monkeypatch.setenv("EMAIL_FROM", "brain@asso.local")

        app = create_http_app(
            GatewayConfig(
                db_dir=embedded_db_dir,
                audit_log=audit_path,
                auth_mode="github",
                jwt_secret=jwt_secret,
                public_url="https://brain.asso.example",
                contacts_db_path=contacts_db,
                contacts_master_key=master_key,
                magic_link_ttl_seconds=900,
            )
        )

        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="https://brain.asso.example",
            ) as client,
        ):
            # Malformed JSON -> 400
            bad_json = await client.post(
                "/oauth/magic-link/request",
                content=b"{invalid",
                headers={"Content-Type": "application/json"},
            )
            assert bad_json.status_code == 400

            # Unknown email -> uniform 202, zero email sent
            unknown_resp = await client.post(
                "/oauth/magic-link/request",
                json={"email": "ghost@asso.example"},
            )
            assert unknown_resp.status_code == 202
            assert unknown_resp.json() == {
                "status": "accepted",
                "message": "If this address is registered, a login link has been sent.",
            }
            assert smtp.messages == []

            # Known Level-3 contact -> identical uniform 202, email delivered with single-use URL
            known_resp = await client.post(
                "/oauth/magic-link/request",
                json={"email": "PRESIDENT@asso.example"},
            )
            assert known_resp.status_code == 202
            assert known_resp.json() == unknown_resp.json()
            assert len(smtp.messages) == 1

            plain_body = _extract_plain_text(smtp.messages[0]["message"])
            url_match = re.search(r"https://brain\.asso\.example/oauth/magic-link/verify\?token=\S+", plain_body)
            assert url_match is not None
            verify_url = url_match.group(0)
            raw_token = parse_qs(urlparse(verify_url).query)["token"][0]

            # Exchange once via GET -> JWT strictly capped at Level 1!
            verify_resp = await client.get(verify_url)
            assert verify_resp.status_code == 200
            tok_payload = verify_resp.json()
            assert tok_payload["user"] == "personne/president-exec"
            assert tok_payload["level"] == 1
            assert tok_payload["expires_in"] == 3600
            assert tok_payload["token_type"] == "Bearer"
            magic_jwt = tok_payload["access_token"]

            # Second replay of the exact same token -> 401 (GET and POST)
            replay_get = await client.get("/oauth/magic-link/verify", params={"token": raw_token})
            assert replay_get.status_code == 401
            replay_post = await client.post("/oauth/magic-link/verify", json={"token": raw_token})
            assert replay_post.status_code == 401

            # Resulting JWT accesses /mcp strictly at Level 1 (cannot see N3 "3 000 €" or budget!)
            n3_search = await client.post(
                "/mcp",
                headers={
                    "Authorization": f"Bearer {magic_jwt}",
                    "Accept": "application/json, text/event-stream",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "chercher", "arguments": {"requete": "3000"}},
                },
            )
            assert n3_search.status_code == 200
            search_sc = n3_search.json()["result"]["structuredContent"]
            assert search_sc["niveau_acces"] == 1
            assert search_sc["total"] == 0

            gala_ctx = await client.post(
                "/mcp",
                headers={
                    "Authorization": f"Bearer {magic_jwt}",
                    "Accept": "application/json, text/event-stream",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "contexte",
                        "arguments": {"entite": "evenement/gala-annuel-2027"},
                    },
                },
            )
            assert gala_ctx.status_code == 200
            ctx_sc = gala_ctx.json()["result"]["structuredContent"]
            assert ctx_sc["niveaux_fusionnes"] == [1]
            assert "budget" not in ctx_sc["frontmatter"]

            # Also test POST /oauth/magic-link/verify happy path + replay rejection.
            await client.post(
                "/oauth/magic-link/request",
                json={"email": "president@asso.example"},
            )
            assert len(smtp.messages) == 2
            plain_body_2 = _extract_plain_text(smtp.messages[1]["message"])
            url_match_2 = re.search(
                r"https://brain\.asso\.example/oauth/magic-link/verify\?token=\S+",
                plain_body_2,
            )
            assert url_match_2 is not None
            raw_token_2 = parse_qs(urlparse(url_match_2.group(0)).query)["token"][0]
            post_ok = await client.post("/oauth/magic-link/verify", json={"token": raw_token_2})
            assert post_ok.status_code == 200
            assert post_ok.json()["level"] == 1
            post_replay = await client.post("/oauth/magic-link/verify", json={"token": raw_token_2})
            assert post_replay.status_code == 401

    # Audit log must record magic_link_login at level 1 without leaking token, email, or JWT.
    raw_audit = audit_path.read_text(encoding="utf-8")
    assert raw_token not in raw_audit
    assert raw_token_2 not in raw_audit
    assert magic_jwt not in raw_audit
    assert "president@asso.example" not in raw_audit
    assert jwt_secret not in raw_audit
    entries = [json.loads(line) for line in raw_audit.splitlines() if line.strip()]
    assert any(
        e["user"] == "personne/president-exec"
        and e["level"] == 1
        and e["action"] == "magic_link_login"
        and e["status"] == "ok"
        for e in entries
    )


@pytest.mark.asyncio
async def test_magic_link_scanner_html_confirm_and_invalid_master_key_503(
    embedded_db_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    contacts_db = tmp_path / "contacts.db"
    master_key = "scanner-test-contacts-master-key-32-bytes!!"
    jwt_secret = "scanner-test-jwt-signing-secret-32-bytes-ok!"
    audit_path = tmp_path / "scanner_audit.jsonl"

    vault = ContactsVault(contacts_db, master_key)
    vault.upsert(
        ContactRecord(
            person_id="personne/president-exec",
            level=3,
            email="president@asso.example",
            full_name="Présidente Exécutive",
        )
    )
    vault.close()

    # 1. Invalid BRAIN_CONTACTS_MASTER_KEY returns HTTP 503 (never unhandled 500).
    bad_key_app = create_http_app(
        GatewayConfig(
            db_dir=embedded_db_dir,
            audit_log=audit_path,
            auth_mode="github",
            jwt_secret=jwt_secret,
            contacts_db_path=contacts_db,
            contacts_master_key="too-short",
        )
    )
    async with (
        bad_key_app.router.lifespan_context(bad_key_app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=bad_key_app),
            base_url="https://brain.asso.example",
        ) as client,
    ):
        req_503 = await client.post(
            "/oauth/magic-link/request",
            json={"email": "president@asso.example"},
        )
        assert req_503.status_code == 503
        assert req_503.json() == {"error": "Magic link authentication is misconfigured"}

        ver_503 = await client.post(
            "/oauth/magic-link/verify",
            json={"token": "some-token"},
        )
        assert ver_503.status_code == 503
        assert ver_503.json() == {"error": "Magic link authentication is misconfigured"}

    # 2. Browser GET (Accept: text/html) renders confirmation form WITHOUT consuming token;
    #    subsequent form POST consumes it once and issues a Level-1 JWT.
    with _local_smtp_server() as smtp:
        monkeypatch.setenv("SMTP_HOST", smtp.host)
        monkeypatch.setenv("SMTP_PORT", str(smtp.port))
        monkeypatch.setenv("EMAIL_FROM", "brain@asso.local")

        app = create_http_app(
            GatewayConfig(
                db_dir=embedded_db_dir,
                audit_log=audit_path,
                auth_mode="github",
                jwt_secret=jwt_secret,
                public_url="https://brain.asso.example",
                contacts_db_path=contacts_db,
                contacts_master_key=master_key,
            )
        )
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="https://brain.asso.example",
            ) as client,
        ):
            req_ok = await client.post(
                "/oauth/magic-link/request",
                json={"email": "president@asso.example"},
            )
            assert req_ok.status_code == 202
            plain_body = _extract_plain_text(smtp.messages[0]["message"])
            match = re.search(
                r"https://brain\.asso\.example/oauth/magic-link/verify\?token=\S+",
                plain_body,
            )
            assert match is not None
            raw_token = parse_qs(urlparse(match.group(0)).query)["token"][0]

            # Email security scanner / browser prefetch with Accept: text/html
            html_resp = await client.get(
                "/oauth/magic-link/verify",
                params={"token": raw_token},
                headers={"Accept": "text/html,application/xhtml+xml"},
            )
            assert html_resp.status_code == 200
            assert "text/html" in html_resp.headers.get("content-type", "")
            assert html_resp.headers.get("cache-control") == "no-store"
            assert html_resp.headers.get("referrer-policy") == "no-referrer"
            assert '<form method="POST" action="/oauth/magic-link/verify">' in html_resp.text
            assert f'value="{raw_token}"' in html_resp.text
            assert "Confirmer la connexion (Niveau 1)" in html_resp.text

            # Repeating GET HTML still succeeds because token was NOT consumed!
            html_resp_2 = await client.get(
                "/oauth/magic-link/verify",
                params={"token": raw_token},
                headers={"Accept": "text/html"},
            )
            assert html_resp_2.status_code == 200

            # Form POST consumes token once and returns Level-1 JWT
            form_resp = await client.post(
                "/oauth/magic-link/verify",
                data={"token": raw_token},
            )
            assert form_resp.status_code == 200
            payload = form_resp.json()
            assert payload["user"] == "personne/president-exec"
            assert payload["level"] == 1
            assert payload["expires_in"] == 3600

            # Replay via form POST or JSON POST now returns 401
            assert (
                await client.post("/oauth/magic-link/verify", data={"token": raw_token})
            ).status_code == 401

    # Audit log created with 0o600 permissions via atomic O_APPEND write
    assert (audit_path.stat().st_mode & 0o777) == 0o600


@pytest.mark.asyncio
async def test_proposer_wires_llm_provider_and_allowed_email_domains(
    embedded_db_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    llm_calls: list[str] = []

    class _FakeLLMProvider:
        def split_text(
            self,
            raw_text: str,
            *,
            default_date: str | None = None,
        ) -> list[dict[str, Any]]:
            llm_calls.append(raw_text)
            return [
                {
                    "id": "note/contact-institutionnel",
                    "type": "note",
                    "niveau": 1,
                    "date": default_date or "2027-04-01",
                    "titre": "Contact institutionnel",
                    "body_md": raw_text,
                }
            ]

    monkeypatch.setattr("gateway.server.get_llm_provider_from_env", lambda: _FakeLLMProvider())
    staging_dir = tmp_path / "staging"
    audit_path = tmp_path / "audit.jsonl"

    app = create_http_app(
        GatewayConfig(
            db_dir=embedded_db_dir,
            audit_log=audit_path,
            auth_mode="static",
            static_tokens_json='{"tok_n1": {"user": "camille", "level": 1}}',
            staging_dir=staging_dir,
            allowed_email_domains=("asso.example",),
        )
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://brain.asso.example",
            headers={"Authorization": "Bearer tok_n1"},
        ) as sdk_http,
        streamable_http_client(
            "https://brain.asso.example/mcp",
            http_client=sdk_http,
            terminate_on_close=False,
        ) as (read_stream, write_stream),
        ClientSession(read_stream, write_stream) as session,
    ):
        await session.initialize()
        res = await session.call_tool(
            "proposer",
            {
                "type": "auto",
                "contenu": "Contact officiel de la permanence : bureau@asso.example.",
            },
        )
        payload = json.loads(res.content[0].text)
        assert payload["statut"] == "propose"
        assert payload["accepted"] is True
        assert llm_calls == ["Contact officiel de la permanence : bureau@asso.example."]

        # Disallowed personal email domain is still blocked!
        res_blocked = await session.call_tool(
            "proposer",
            {
                "type": "auto",
                "contenu": "Contacter camille.perso@gmail.com pour le rendez-vous.",
            },
        )
        blocked_payload = json.loads(res_blocked.content[0].text)
        assert blocked_payload["statut"] == "rejete"
