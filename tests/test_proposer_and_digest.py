"""Comprehensive tests for proposer/, digest/, SMTP mailer, and bootstrap_asso_repos.py."""

from __future__ import annotations

import base64
import datetime as dt
import email
import email.policy
import json
import socket
import sqlite3
import subprocess
import sys
import threading
import types
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from digest.cli import main as digest_cli_main
from digest.generator import generate_weekly_digest, send_weekly_digest
from digest.mailer import Mailer, MailerError, SMTPConfig
from indexer.cli import main as indexer_main
from proposer.backends import GitHubPRBackend, LocalGitPRBackend
from proposer.metrics import compute_pr_governance_metrics
from proposer.service import ProposalService

REPO_ROOT = Path(__file__).resolve().parent.parent
TESTDATA_DIR = REPO_ROOT / "testdata"
BOOTSTRAP_SCRIPT = REPO_ROOT / "scripts" / "bootstrap_asso_repos.py"


class _MinimalSMTPServer:
    """In-process RFC 5321 SMTP capture server for unauthenticated Mailpit-style testing."""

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
                            "rcpt_to": rcpt_to,
                            "raw": raw_msg,
                            "message": parsed,
                        }
                    )
                    rcpt_to = []
                    conn.sendall(b"250 Queued\r\n")
                elif upper == "QUIT":
                    conn.sendall(b"221 Bye\r\n")
                    break
                elif upper == "NOOP":
                    conn.sendall(b"250 OK\r\n")
                elif upper == "RSET":
                    mail_from = ""
                    rcpt_to = []
                    conn.sendall(b"250 OK\r\n")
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


def _extract_email_bodies(msg: email.message.EmailMessage) -> tuple[str, str]:
    plain = ""
    html_part = ""
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            if ctype == "text/plain":
                plain += part.get_content()
            elif ctype == "text/html":
                html_part += part.get_content()
    else:
        plain = msg.get_content()
    return plain, html_part


def _git(repo_dir: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(repo_dir), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


@pytest.fixture()
def built_db_dir(tmp_path: Path) -> Path:
    db_dir = tmp_path / "db"
    rc = indexer_main(
        [
            "rebuild",
            "--all",
            "--n1",
            str(TESTDATA_DIR / "n1"),
            "--n2",
            str(TESTDATA_DIR / "n2"),
            "--n3",
            str(TESTDATA_DIR / "n3"),
            "--db-dir",
            str(db_dir),
        ]
    )
    assert rc == 0
    return db_dir


def test_local_git_proposal_lifecycle_merge_and_reject(tmp_path: Path) -> None:
    staging = tmp_path / "staging"
    backend = LocalGitPRBackend(staging)
    service = ProposalService(backend=backend)

    # 1. Valid N1 event proposal -> creates branch & PR; main stays untouched until merged!
    ev_doc = {
        "id": "evenement/forum-alumni-2027",
        "type": "evenement",
        "niveau": 1,
        "titre": "Forum Alumni 2027",
        "date": "2027-06-12",
        "lieu": "Campus Nord",
        "resume": "Forum annuel des alumni le 12 juin 2027 au Campus Nord.",
        "body": "# Forum Alumni 2027\n\nRencontre ouverte à tous les membres.\n",
    }
    res = service.propose("evenement", ev_doc, author="camille-durand", author_level=1)
    assert res["accepted"] is True
    assert res["status"] == "proposed"
    assert len(res["prs"]) == 1

    pr = res["prs"][0]
    assert pr["level"] == 1
    assert pr["repo_name"] == "brain-n1"
    assert pr["status"] == "open"
    assert pr["branch"].startswith("proposer/evenement/forum-alumni-2027-")

    repo_n1 = staging / "brain-n1"
    assert _git(repo_n1, "branch", "--show-current") == "main"
    assert not (repo_n1 / "evenements" / "forum-alumni-2027.md").exists()
    branches = _git(repo_n1, "branch", "--list", pr["branch"])
    assert pr["branch"] in branches

    # Merge PR -> file now lands on main!
    decided = backend.decide_pr(pr["pr_id"], "merged", reviewer="alex-martin")
    assert decided["status"] == "merged"
    assert decided["reviewer"] == "alex-martin"
    assert decided["decided_at"] is not None
    assert (repo_n1 / "evenements" / "forum-alumni-2027.md").is_file()

    # 2. Rejected PR -> deletes branch, leaves main clean!
    ev_reject = {
        "id": "evenement/soiree-annulee",
        "type": "evenement",
        "niveau": 1,
        "resume": "Soirée test qui sera rejetée par le validateur.",
    }
    res_rej = service.propose("evenement", ev_reject, author="camille-durand", author_level=1)
    pr_rej = res_rej["prs"][0]
    rej = backend.decide_pr(pr_rej["pr_id"], "rejected", reviewer="alex-martin")
    assert rej["status"] == "rejected"
    assert rej["decided_at"] is not None
    assert not (repo_n1 / "evenements" / "soiree-annulee.md").exists()
    assert _git(repo_n1, "branch", "--list", pr_rej["branch"]) == ""

    listed = backend.list_prs(level=1)
    assert len(listed) == 2


def test_default_level_3_and_auto_elevation_to_n3(tmp_path: Path) -> None:
    staging = tmp_path / "staging"
    backend = LocalGitPRBackend(staging)
    service = ProposalService(backend=backend)

    # 1. Omitted niveau in structured dict defaults to 3!
    res_omitted = service.propose(
        "evenement",
        {
            "id": "evenement/atelier-sans-niveau",
            "resume": "Atelier sans niveau explicite routé vers niveau 3 par défaut.",
        },
        author="membre-a",
        author_level=1,
    )
    assert res_omitted["accepted"] is True
    assert res_omitted["prs"][0]["level"] == 3
    assert res_omitted["prs"][0]["repo_name"] == "brain-n3"

    # 2. Raw unstructured text without frontmatter or splitter -> note/<date>-<slug> at niveau 3!
    raw_note = "Note libre sur les prochaines orientations stratégiques de l'association."
    res_raw = service.propose("auto", raw_note, author="membre-a", author_level=1)
    assert res_raw["accepted"] is True
    pr_raw = res_raw["prs"][0]
    assert pr_raw["level"] == 3
    assert pr_raw["entity_type"] == "note"
    today = dt.date.today().isoformat()
    assert pr_raw["entity_id"].startswith(f"note/{today}-")

    # 3. Claimed niveau=1 with montant=3000 -> auto-elevated to niveau 3!
    res_montant = service.propose(
        "evenement",
        {
            "id": "evenement/sponsor-gala",
            "niveau": 1,
            "montant": 3000,
            "resume": "Événement test incluant un montant sensible.",
        },
        author="membre-a",
        author_level=1,
    )
    assert res_montant["accepted"] is True
    assert res_montant["prs"][0]["level"] == 3
    assert res_montant["elevations"][0]["claimed_level"] == 1
    assert res_montant["elevations"][0]["effective_level"] == 3

    # 4. Claimed niveau=1 with budget=5000 -> auto-elevated to niveau 3!
    res_budget = service.propose(
        "projet",
        {
            "id": "projet/refonte-site",
            "niveau": 1,
            "budget": 5000,
            "resume": "Projet test incluant un budget prévisionnel.",
        },
        author="membre-a",
        author_level=1,
    )
    assert res_budget["accepted"] is True
    assert res_budget["prs"][0]["level"] == 3

    # Ensure nothing leaked into brain-n1!
    assert backend.list_prs(level=1) == []
    assert len(backend.list_prs(level=3)) == 4


def test_splitter_fn_duck_typed_multi_facet(tmp_path: Path) -> None:
    backend = LocalGitPRBackend(tmp_path / "staging")
    service = ProposalService(backend=backend)

    class _FakeFacet:
        def __init__(self, entity_type: str, frontmatter: dict[str, Any], body: str) -> None:
            self.entity_type = entity_type
            self.frontmatter = frontmatter
            self.body = body

    def fake_splitter(_raw: str) -> list[_FakeFacet]:
        return [
            _FakeFacet(
                "evenement",
                {
                    "id": "evenement/meetup-lyon",
                    "niveau": 1,
                    "date": "2027-05-10",
                    "resume": "Meetup alumni public à Lyon le 10 mai 2027.",
                },
                "Rencontre publique.",
            ),
            _FakeFacet(
                "contribution",
                {
                    "id": "contribution/acme-meetup",
                    "niveau": 1,  # Attempted downgrade: montant forces N3!
                    "montant": 1500,
                    "evenements": ["evenement/meetup-lyon"],
                    "resume": "Dotation partenaire pour le meetup.",
                },
                "Dotation confidentielle.",
            ),
        ]

    res = service.propose(
        "auto",
        "Meetup Lyon le 10 mai avec une dotation partenaire.",
        author="alex",
        author_level=2,
        splitter_fn=fake_splitter,
    )
    assert res["accepted"] is True
    assert len(res["prs"]) == 2
    by_type = {p["entity_type"]: p for p in res["prs"]}
    assert by_type["evenement"]["level"] == 1
    assert by_type["contribution"]["level"] == 3


def test_rgpd_and_validation_gates_block_before_git(tmp_path: Path) -> None:
    staging = tmp_path / "staging"
    backend = LocalGitPRBackend(staging)
    service = ProposalService(backend=backend)

    # Personal email in body -> rejected!
    res_email = service.propose(
        "note",
        {
            "id": "note/contact-perso",
            "niveau": 1,
            "resume": "Note contenant une adresse personnelle.",
            "body": "Contacter jean.dupont@gmail.com rapidement.",
        },
        author="alex",
        author_level=1,
    )
    assert res_email["accepted"] is False
    assert any(err["rule"] == "rgpd" for err in res_email["errors"])

    # Phone number in body -> rejected!
    res_phone = service.propose(
        "note",
        {
            "id": "note/tel-perso",
            "niveau": 1,
            "resume": "Note contenant un numéro de téléphone.",
            "body": "Appeler au 06 12 34 56 78 demain.",
        },
        author="alex",
        author_level=1,
    )
    assert res_phone["accepted"] is False
    assert any(err["rule"] == "rgpd" for err in res_phone["errors"])

    # Resume > 50 words -> rejected!
    res_long = service.propose(
        "note",
        {
            "id": "note/resume-long",
            "niveau": 1,
            "resume": " ".join(["mot"] * 55),
        },
        author="alex",
        author_level=1,
    )
    assert res_long["accepted"] is False
    assert any(err["rule"] == "resume_length" for err in res_long["errors"])

    # Zero PRs or branches created!
    assert backend.list_prs() == []
    for lvl in (1, 2, 3):
        branches = _git(staging / f"brain-n{lvl}", "branch", "--list")
        assert branches == "* main"


def test_cross_level_link_validation_against_sqlite(tmp_path: Path, built_db_dir: Path) -> None:
    backend = LocalGitPRBackend(tmp_path / "staging")
    service = ProposalService(backend=backend, known_entities_db_dir=built_db_dir)

    # N1 linking to N3-only entity -> rejected with uniform non-leaking message!
    res_leak = service.propose(
        "evenement",
        {
            "id": "evenement/test-leak",
            "niveau": 1,
            "resume": "Test de lien vers entité confidentielle.",
            "body": "Voir [[contribution/acme-gala-2027]] pour détails.",
        },
        author="membre-a",
        author_level=1,
    )
    assert res_leak["accepted"] is False
    assert any(err["rule"] == "cross_level_link" for err in res_leak["errors"])
    msg_leak = res_leak["errors"][0]["message"]
    assert "niveau 3" not in msg_leak.lower()
    assert "level 3" not in msg_leak.lower()

    # N1 linking to non-existent entity -> same uniform error wording!
    res_missing = service.propose(
        "evenement",
        {
            "id": "evenement/test-missing",
            "niveau": 1,
            "resume": "Test de lien vers entité inexistante.",
            "body": "Voir [[contribution/inexistante-999]] pour détails.",
        },
        author="membre-a",
        author_level=1,
    )
    assert res_missing["accepted"] is False
    assert res_missing["errors"][0]["rule"] == "cross_level_link"

    # N1 linking to N1 entity (organisation/acme-corp) -> accepted!
    res_ok = service.propose(
        "evenement",
        {
            "id": "evenement/test-ok",
            "niveau": 1,
            "partenaires": ["organisation/acme-corp"],
            "resume": "Événement public lié à un partenaire annoncé.",
        },
        author="membre-a",
        author_level=1,
    )
    assert res_ok["accepted"] is True
    assert backend.list_prs(level=1)[0]["entity_id"] == "evenement/test-ok"


def test_level1_propose_never_opens_n2_n3_and_has_no_existence_oracle(
    tmp_path: Path,
    built_db_dir: Path,
) -> None:
    backend = LocalGitPRBackend(tmp_path / "staging")
    service = ProposalService(
        backend=backend,
        known_entities_db_dir=built_db_dir,
        allowed_email_domains=("asso-officiel.org",),
    )

    n2_path = built_db_dir / "n2.db"
    n3_path = built_db_dir / "n3.db"
    n2_path.chmod(0o000)
    n3_path.chmod(0o000)
    try:
        # 1. Valid N1 proposal succeeds even when n2.db and n3.db are unreadable (chmod 000)
        res_n1 = service.propose(
            "evenement",
            {
                "id": "evenement/public-ok",
                "niveau": 1,
                "partenaires": ["organisation/acme-corp"],
                "resume": "Événement public avec contact institutional@asso-officiel.org.",
            },
            author="membre-l1",
            author_level=1,
        )
        assert res_n1["accepted"] is True

        # 2. N3-escalated proposals linking to real vs non-existent N3 IDs return identical accepted=True (zero oracle!)
        res_real = service.propose(
            "evenement",
            {
                "id": "evenement/escalated-real",
                "niveau": 1,
                "montant": 3000,
                "resume": "Proposition escaladée vers niveau 3 (référence réelle).",
                "body": "Référence [[contribution/acme-gala-2027]].",
            },
            author="membre-l1",
            author_level=1,
        )
        res_fake = service.propose(
            "evenement",
            {
                "id": "evenement/escalated-fake",
                "niveau": 1,
                "montant": 3000,
                "resume": "Proposition escaladée vers niveau 3 (référence fictive).",
                "body": "Référence [[contribution/fake-999]].",
            },
            author="membre-l1",
            author_level=1,
        )
        assert res_real["accepted"] is True
        assert res_fake["accepted"] is True
        assert res_real["status"] == res_fake["status"] == "proposed"
        assert res_real["prs"][0]["level"] == res_fake["prs"][0]["level"] == 3
        assert res_real["errors"] == res_fake["errors"] == []

        # 3. Non-escalated N1 proposals still reject both real N3 & fake IDs identically without touching n2/n3
        rej_real = service.propose(
            "evenement",
            {
                "id": "evenement/probe-real",
                "niveau": 1,
                "resume": "Test sonde N3 réelle.",
                "body": "Voir [[contribution/acme-gala-2027]].",
            },
            author="membre-l1",
            author_level=1,
        )
        rej_fake = service.propose(
            "evenement",
            {
                "id": "evenement/probe-fake",
                "niveau": 1,
                "resume": "Test sonde N3 fictive.",
                "body": "Voir [[contribution/fake-999]].",
            },
            author="membre-l1",
            author_level=1,
        )
        assert rej_real["accepted"] is False
        assert rej_fake["accepted"] is False
        assert rej_real["errors"][0]["rule"] == rej_fake["errors"][0]["rule"] == "cross_level_link"
    finally:
        n2_path.chmod(0o644)
        n3_path.chmod(0o644)

    # Cross-process flock files created for staging repos and PR metadata
    assert (tmp_path / "staging" / ".brain-n1.lock").is_file()
    assert (tmp_path / "staging" / ".brain-n2.lock").is_file()
    assert (tmp_path / "staging" / ".brain-n3.lock").is_file()
    assert (tmp_path / "staging" / ".prs.lock").is_file()


def test_validator_notification_email_redacts_n3_secrets(tmp_path: Path) -> None:
    backend = LocalGitPRBackend(tmp_path / "staging")
    with _local_smtp_server() as smtp:
        mailer = Mailer(SMTPConfig(host=smtp.host, port=smtp.port, sender="brain@asso.local"))
        service = ProposalService(
            backend=backend,
            mailer=mailer,
            validator_emails_by_level={
                1: ["com@asso.local"],
                3: ["bureau@asso.local"],
            },
        )

        # Level 3 proposal containing sensitive amount "3 000 €"
        res_n3 = service.propose(
            "contribution",
            {
                "id": "contribution/acme-secret-2027",
                "niveau": 3,
                "titre": "Dotation confidentielle Acme 3 000 €",
                "montant": 3000,
                "devise": "EUR",
                "resume": "Contribution secrète de 3 000 € pour le gala.",
                "body": "Versement confidentiel de 3 000 € attendu.",
            },
            author="tresorier",
            author_level=3,
        )
        assert res_n3["accepted"] is True
        assert res_n3["notifications"][0]["status"] == "sent"

        # Level 1 proposal
        res_n1 = service.propose(
            "evenement",
            {
                "id": "evenement/cafe-alumni",
                "niveau": 1,
                "titre": "Café Alumni de Printemps",
                "resume": "Rencontre conviviale ouverte à tous les membres.",
            },
            author="camille",
            author_level=1,
        )
        assert res_n1["accepted"] is True
        assert res_n1["notifications"][0]["status"] == "sent"

    assert len(smtp.messages) == 2
    n3_msg = smtp.messages[0]["message"]
    n3_plain, n3_html = _extract_email_bodies(n3_msg)
    n3_combined = f"{n3_msg['Subject']}\n{n3_plain}\n{n3_html}"
    assert "contribution/acme-secret-2027" in n3_combined
    assert "tresorier" in n3_combined
    assert res_n3["prs"][0]["url"] in n3_combined
    for secret in ("3 000 €", "3 000", "3000", "Dotation confidentielle", "Versement confidentiel"):
        assert secret not in n3_combined

    n1_msg = smtp.messages[1]["message"]
    n1_plain, _ = _extract_email_bodies(n1_msg)
    assert "Café Alumni de Printemps" in n1_plain


def test_mailer_dry_run_header_injection_and_error_redaction() -> None:
    dry_mailer = Mailer(SMTPConfig.from_env({}))
    res = dry_mailer.send_email(["a@example.org"], "Test UTF-8 éà", "Bonjour éà")
    assert res["status"] == "dry_run"
    assert res["recipient_count"] == 1

    with pytest.raises(ValueError):
        dry_mailer.send_email(["a@example.org"], "Bad\r\nBcc: evil@example.org", "body")

    bad_mailer = Mailer(
        SMTPConfig(
            host="127.0.0.1",
            port=1,  # Closed port triggers ConnectionRefusedError
            username="smtp-user",
            password="SUPER_SECRET_PASSWORD_999",
        )
    )
    with pytest.raises(MailerError) as exc_info:
        bad_mailer.send_email(["secret-member@example.org"], "Subj", "Body")
    err_text = str(exc_info.value)
    assert "SUPER_SECRET_PASSWORD_999" not in err_text
    assert "secret-member@example.org" not in err_text


def test_github_pr_backend_mock_transport() -> None:
    calls: list[tuple[str, str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        calls.append((request.method, request.url.path, body))

        if request.method == "GET" and request.url.path == "/repos/Alumni-SJIM/brain-n1/git/ref/heads/main":
            return httpx.Response(200, json={"object": {"sha": "abc123def"}})
        if request.method == "POST" and request.url.path == "/repos/Alumni-SJIM/brain-n1/git/refs":
            return httpx.Response(201, json={"ref": body["ref"]})
        if (
            request.method == "PUT"
            and request.url.path == "/repos/Alumni-SJIM/brain-n1/contents/evenements/gala-2027.md"
        ):
            decoded = base64.b64decode(body["content"]).decode("utf-8")
            assert "Gala 2027" in decoded
            return httpx.Response(201, json={"content": {"path": "evenements/gala-2027.md"}})
        if request.method == "POST" and request.url.path == "/repos/Alumni-SJIM/brain-n1/pulls":
            assert "Checklist de validation" in body["body"]
            return httpx.Response(
                201,
                json={
                    "number": 42,
                    "html_url": "https://github.com/Alumni-SJIM/brain-n1/pull/42",
                    "created_at": "2026-12-22T10:00:00Z",
                },
            )
        if request.method == "GET" and request.url.path == "/repos/Alumni-SJIM/brain-n1/pulls":
            return httpx.Response(
                200,
                json=[
                    {
                        "number": 42,
                        "state": "open",
                        "merged_at": None,
                        "closed_at": None,
                        "created_at": "2026-12-22T10:00:00Z",
                        "html_url": "https://github.com/Alumni-SJIM/brain-n1/pull/42",
                        "title": "propose(evenement): evenement/gala-2027",
                        "head": {"ref": "proposer/evenement/gala-2027-1234"},
                        "user": {"login": "camille"},
                    }
                ],
            )
        if request.method == "PUT" and request.url.path == "/repos/Alumni-SJIM/brain-n1/pulls/42/merge":
            return httpx.Response(200, json={"merged": True})
        if request.method == "PATCH" and request.url.path == "/repos/Alumni-SJIM/brain-n1/pulls/42":
            return httpx.Response(200, json={"state": "closed"})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    backend = GitHubPRBackend(
        token="ghp_test_token_value",
        org_or_owner="Alumni-SJIM",
        repo_names={1: "brain-n1", 2: "brain-n2", 3: "brain-n3"},
        transport=httpx.MockTransport(handler),
    )

    pr = backend.create_proposal_pr(
        level=1,
        branch="proposer/evenement/gala-2027-1234",
        target_path="evenements/gala-2027.md",
        content="---\nid: evenement/gala-2027\n---\nGala 2027\n",
        entity_id="evenement/gala-2027",
        entity_type="evenement",
        title="propose(evenement): evenement/gala-2027",
        body="### Checklist de validation humaine\n- [ ] OK\n",
        author="camille",
    )
    assert pr.pr_id == "n1-42"
    assert pr.url == "https://github.com/Alumni-SJIM/brain-n1/pull/42"
    assert [c[0] for c in calls] == ["GET", "POST", "PUT", "POST"]

    listed = backend.list_prs(level=1)
    assert len(listed) == 1
    assert listed[0]["status"] == "open"

    merged = backend.decide_pr("n1-42", "merged", reviewer="alex")
    assert merged["status"] == "merged"

    rejected = backend.decide_pr("n1-42", "rejected", reviewer="alex")
    assert rejected["status"] == "rejected"


def test_pr_governance_metrics_kpi_and_rubber_stamp() -> None:
    # 6 merged, 0 rejected, fast validation (< 72h) -> rubber_stamp_warning=True!
    prs = [
        {
            "status": "merged",
            "created_at": f"2026-12-10T0{i}:00:00Z",
            "decided_at": f"2026-12-11T0{i}:00:00Z",  # 24h latency
        }
        for i in range(6)
    ] + [{"status": "open", "created_at": "2026-12-20T00:00:00Z", "decided_at": None}]

    metrics = compute_pr_governance_metrics(prs)
    assert metrics["total_prs"] == 7
    assert metrics["open_count"] == 1
    assert metrics["merged_count"] == 6
    assert metrics["rejected_count"] == 0
    assert metrics["decided_count"] == 6
    assert metrics["rejection_rate"] == 0.0
    assert metrics["median_validation_hours"] == 24.0
    assert metrics["median_under_72h"] is True
    assert metrics["rubber_stamp_warning"] is True

    # Healthy rejection rate & slow latency (> 72h)
    mixed = [
        {"status": "merged", "created_at": "2026-12-01T00:00:00Z", "decided_at": "2026-12-05T00:00:00Z"}
        for _ in range(4)
    ] + [
        {"status": "rejected", "created_at": "2026-12-01T00:00:00Z", "decided_at": "2026-12-05T00:00:00Z"}
    ]
    m2 = compute_pr_governance_metrics(mixed)
    assert m2["rejection_rate"] == 0.2
    assert m2["median_validation_hours"] == 96.0
    assert m2["median_under_72h"] is False
    assert m2["rubber_stamp_warning"] is False

    # Empty input
    m0 = compute_pr_governance_metrics([])
    assert m0["total_prs"] == 0
    assert m0["median_validation_hours"] is None
    assert m0["median_under_72h"] is False
    assert m0["rubber_stamp_warning"] is False


def test_weekly_digest_strict_level_isolation_and_cli(
    built_db_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Seed one open N2 task and one open N3 task into n2.db / n3.db
    for lvl, task_id, title in (
        (2, "task-n2-logistique", "Confirmer le traiteur du gala"),
        (3, "task-n3-budget", "Valider virement secret 3000"),
    ):
        conn = sqlite3.connect(built_db_dir / f"n{lvl}.db")
        with conn:
            conn.execute(
                """
                INSERT INTO tasks (task_id, projet_id, title, status, assignee, due_date, url, niveau)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (task_id, "projet/ag-2027", title, "In Progress", "personne/alex-martin", "2027-01-15", None, lvl),
            )
        conn.close()

    # chmod 000 on n3.db PROVES level 2 digest never opens n3.db!
    n3_path = built_db_dir / "n3.db"
    n3_path.chmod(0o000)
    try:
        digest_l2 = generate_weekly_digest(built_db_dir, level=2, since_date="2026-12-01")
    finally:
        n3_path.chmod(0o644)

    l2_all = f"{digest_l2['subject']}\n{digest_l2['markdown_body']}\n{digest_l2['html_body']}"
    assert digest_l2["stats"]["levels_read"] == [1, 2]
    assert "decision/2026-12-10-date-ag" in l2_all
    assert "reunion/2026-12-10-comite-orga" in l2_all
    assert "projet/ag-2027" in l2_all
    assert "Confirmer le traiteur du gala" in l2_all
    for forbidden in ("3000", "3 000", "acme-gala-2027", "partenariats-pole", "2026-12-16-bureau", "task-n3-budget"):
        assert forbidden not in l2_all

    # Level 3 digest includes N3 decisions, meetings, tasks, and contribution 3 000 €!
    digest_l3 = generate_weekly_digest(built_db_dir, level=3, since_date="2026-12-01")
    l3_all = f"{digest_l3['subject']}\n{digest_l3['markdown_body']}\n{digest_l3['html_body']}"
    assert digest_l3["stats"]["levels_read"] == [1, 2, 3]
    assert "contribution/acme-gala-2027" in l3_all
    assert "3 000" in l3_all
    assert "decision/2026-12-16-partenariats-pole" in l3_all
    assert "reunion/2026-12-16-bureau" in l3_all
    assert "Valider virement secret 3000" in l3_all

    # Invalid level / date checks
    with pytest.raises(ValueError):
        generate_weekly_digest(built_db_dir, level=4)
    with pytest.raises(ValueError):
        generate_weekly_digest(built_db_dir, level=2, since_date="not-a-date")

    # Delivery via send_weekly_digest + local SMTP server
    with _local_smtp_server() as smtp:
        mailer = Mailer(SMTPConfig(host=smtp.host, port=smtp.port, sender="brain@asso.local"))
        send_res = send_weekly_digest(
            built_db_dir,
            level=2,
            recipients=["leader@asso.local"],
            mailer=mailer,
            since_date="2026-12-01",
        )
        assert send_res["delivery"]["status"] == "sent"
        assert len(smtp.messages) == 1
        plain, html_body = _extract_email_bodies(smtp.messages[0]["message"])
        assert "3 000" not in plain and "3 000" not in html_body
        assert "Confirmer le traiteur du gala" in plain

        # CLI `brain-digest preview`
        rc_prev = digest_cli_main(
            ["preview", "--level", "2", "--db-dir", str(built_db_dir), "--since", "2026-12-01"]
        )
        assert rc_prev == 0
        out_prev = capsys.readouterr().out
        assert "Récapitulatif hebdomadaire — Niveau 2" in out_prev
        assert "3 000" not in out_prev

        # CLI `brain-digest send --contacts-db ...` dynamically imports contacts.store.ContactsVault
        fake_contacts_pkg = types.ModuleType("contacts")
        fake_store_mod = types.ModuleType("contacts.store")
        queried_levels: list[int] = []

        class _FakeContactsVault:
            def __init__(self, db_path: Path) -> None:
                assert db_path == built_db_dir / "contacts.db"

            def list_digest_recipients(self, *, target_level: int) -> list[str]:
                queried_levels.append(target_level)
                return ["bureau-optin@asso.local"]

            def close(self) -> None:
                pass

        fake_store_mod.ContactsVault = _FakeContactsVault  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "contacts", fake_contacts_pkg)
        monkeypatch.setitem(sys.modules, "contacts.store", fake_store_mod)
        monkeypatch.setenv("SMTP_HOST", smtp.host)
        monkeypatch.setenv("SMTP_PORT", str(smtp.port))

        rc_send = digest_cli_main(
            [
                "send",
                "--level",
                "3",
                "--db-dir",
                str(built_db_dir),
                "--contacts-db",
                str(built_db_dir / "contacts.db"),
                "--since",
                "2026-12-01",
            ]
        )
        assert rc_send == 0
        assert queried_levels == [3]
        assert len(smtp.messages) == 2


def test_send_weekly_digest_sends_individually_per_recipient(built_db_dir: Path) -> None:
    with _local_smtp_server() as smtp:
        mailer = Mailer(SMTPConfig(host=smtp.host, port=smtp.port, sender="brain@asso.local"))
        res = send_weekly_digest(
            built_db_dir,
            level=2,
            recipients=["alice@asso.local", "bob@asso.local", "ALICE@asso.local"],
            mailer=mailer,
            since_date="2026-12-01",
        )
    assert res["delivery"]["status"] == "sent"
    assert res["delivery"]["recipient_count"] == 2
    assert res["delivery"]["sent_count"] == 2
    assert len(smtp.messages) == 2

    to_headers = [str(item["message"]["To"]) for item in smtp.messages]
    assert to_headers == ["alice@asso.local", "bob@asso.local"]
    assert "bob@asso.local" not in to_headers[0]
    assert "alice@asso.local" not in to_headers[1]


def test_bootstrap_asso_repos_dry_run(tmp_path: Path) -> None:
    out_dir = tmp_path / "workflows"
    res = subprocess.run(
        [
            sys.executable,
            str(BOOTSTRAP_SCRIPT),
            "--org",
            "Alumni-SJIM",
            "--output-dir",
            str(out_dir),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0
    stdout = res.stdout
    assert "DRY RUN" in stdout
    for lvl in (1, 2, 3):
        assert f"Alumni-SJIM/brain-n{lvl}" in stdout
        assert f"name=niveau-{lvl}" in stdout
        assert f"orgs/Alumni-SJIM/teams/niveau-{lvl}/repos/Alumni-SJIM/brain-n{lvl}" in stdout
        wf_file = out_dir / f"brain-n{lvl}" / ".github" / "workflows" / "validate-content.yml"
        assert wf_file.is_file()
        wf_data = yaml.safe_load(wf_file.read_text(encoding="utf-8"))
        assert wf_data["jobs"]["validate"]["with"]["level"] == lvl
        assert "validate-content.yml@v1.0.0" in wf_data["jobs"]["validate"]["uses"]
    assert "parent_team_id=<NIVEAU_1_TEAM_ID>" in stdout
    assert "parent_team_id=<NIVEAU_2_TEAM_ID>" in stdout
    assert '"required_approving_review_count": 1' in stdout
    assert '"validate / Validate YAML Schema, Links, Level Coherence & RGPD"' in stdout

    # Invalid org slug must fail closed
    bad = subprocess.run(
        [sys.executable, str(BOOTSTRAP_SCRIPT), "--org", "bad;rm -rf /"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad.returncode != 0

    # Invalid allowed-email-domains (YAML injection chars) must fail closed
    bad_domains = subprocess.run(
        [
            sys.executable,
            str(BOOTSTRAP_SCRIPT),
            "--org",
            "Alumni-SJIM",
            "--allowed-email-domains",
            'asso.fr"\n  evil: true',
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_domains.returncode != 0
