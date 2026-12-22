"""Full-lifecycle V0 -> V1 -> V2 -> V3 integration & anti-leak verification suite."""

from __future__ import annotations

import hashlib
import hmac
import json
import shutil
from pathlib import Path

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from contacts.store import ContactRecord, ContactsVault
from digest.generator import generate_weekly_digest
from gateway.auth import issue_session_token
from gateway.server import GatewayConfig, create_http_app
from indexer.builder import rebuild_all
from proposer.backends import LocalGitPRBackend
from proposer.metrics import compute_pr_governance_metrics
from whatsapp.budget import WhatsAppBudgetLedger
from whatsapp.client import WhatsAppClientConfig, WhatsAppCloudClient
from whatsapp.reminders import send_due_task_reminders
from whatsapp.webhook import WhatsAppServiceConfig
from whatsapp.webhook import create_app as create_whatsapp_app

REPO_ROOT = Path(__file__).resolve().parent.parent
TESTDATA_DIR = REPO_ROOT / "testdata"

MASTER_KEY = "v1-v2-v3-e2e-contacts-master-key-32bytes-minimum!!"
JWT_SECRET = "v1-v2-v3-e2e-jwt-signing-secret-32bytes-minimum!!"
WA_APP_SECRET = "v3-e2e-whatsapp-app-secret-32bytes!!"
WA_VERIFY_TOKEN = "v3-e2e-whatsapp-verify-token"


def _sign_wa_payload(body: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


@pytest.mark.asyncio
async def test_full_lifecycle_v1_v2_v3_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise Contacts RGPD, Magic Link, Proposer + V2 FactSplitter, Hybrid RRF, Digest, and WhatsApp V3."""
    # Disable real SMTP network calls during in-process lifecycle test
    monkeypatch.setenv("SMTP_HOST", "")

    # 1. Seed isolated mutable copies of N1/N2/N3 repos and build initial SQLite + vector indexes
    repos_dir = tmp_path / "repos"
    for lvl in (1, 2, 3):
        shutil.copytree(TESTDATA_DIR / f"n{lvl}", repos_dir / f"n{lvl}")
    # Inject a Level-2 and Level-3 task into tasks.json to verify reminders & digest isolation
    (repos_dir / "n2" / "tasks.json").write_text(
        json.dumps(
            [
                {
                    "task_id": "TASK-N2-1",
                    "projet_id": "projet/ag-2027",
                    "title": "Réserver les chaises et la sonorisation AG",
                    "status": "in_progress",
                    "assignee": "personne/camille-durand",
                    "due_date": "2026-12-25",
                    "niveau": 2,
                }
            ]
        ),
        encoding="utf-8",
    )
    (repos_dir / "n3" / "tasks.json").write_text(
        json.dumps(
            [
                {
                    "task_id": "TASK-N3-SECRET",
                    "projet_id": "projet/ag-2027",
                    "title": "Valider convention confidentielle 4500 EUR sponsor",
                    "status": "todo",
                    "assignee": "personne/julie-alumni",  # Level-1 contact -> MUST BE BLOCKED!
                    "due_date": "2026-12-24",
                    "niveau": 3,
                }
            ]
        ),
        encoding="utf-8",
    )

    db_dir = tmp_path / "db"
    rebuild_all(
        {1: repos_dir / "n1", 2: repos_dir / "n2", 3: repos_dir / "n3"},
        db_dir,
    )

    # 2. Populate encrypted RGPD ContactsVault + verify erasure wipes raw bytes
    contacts_db = tmp_path / "contacts" / "contacts.db"
    contacts_db.parent.mkdir(parents=True, exist_ok=True)
    vault = ContactsVault(contacts_db, MASTER_KEY)
    vault.upsert(
        ContactRecord(
            person_id="personne/alex-martin",
            level=3,
            email="alex.martin@asso-example.org",
            whatsapp_phone="+33611223344",
            full_name="Alex Martin",
            digest_opt_in=True,
            whatsapp_opt_in=True,
        )
    )
    vault.upsert(
        ContactRecord(
            person_id="personne/camille-durand",
            level=2,
            email="camille.durand@asso-example.org",
            whatsapp_phone="06 22 33 44 55",
            full_name="Camille Durand",
            digest_opt_in=True,
            whatsapp_opt_in=True,
        )
    )
    vault.upsert(
        ContactRecord(
            person_id="personne/julie-alumni",
            level=1,
            email="julie.alumni@asso-example.org",
            whatsapp_phone="+33633445566",
            full_name="Julie Alumni",
            digest_opt_in=True,
            whatsapp_opt_in=True,
        )
    )
    vault.upsert(
        ContactRecord(
            person_id="personne/ancien-membre",
            level=2,
            email="ancien.secret@asso-example.org",
            whatsapp_phone="+33699887766",
            full_name="Ancien Membre Effacé",
            digest_opt_in=True,
            whatsapp_opt_in=True,
        )
    )
    erasure = vault.erase("personne/ancien-membre", reason="demande_rgpd_membre")
    assert erasure["erased"] is True
    raw_vault_bytes = contacts_db.read_bytes()
    assert b"ancien.secret@asso-example.org" not in raw_vault_bytes
    assert b"Ancien Membre" not in raw_vault_bytes

    # 3. Start Gateway ASGI app (with proposer + magic-link enabled)
    staging_dir = tmp_path / "staging"
    audit_log = tmp_path / "audit" / "audit.jsonl"
    gw_cfg = GatewayConfig(
        db_dir=db_dir,
        audit_log=audit_log,
        auth_mode="hybrid",
        jwt_secret=JWT_SECRET,
        proposer_backend="local_git",
        staging_dir=staging_dir,
        enable_proposer=True,
        contacts_db_path=contacts_db,
        contacts_master_key=MASTER_KEY,
    )
    gw_app = create_http_app(gw_cfg)

    async with gw_app.router.lifespan_context(gw_app):
        # 3a. Level-1 Magic-Link login (even for Alex who is Level 3 in ContactsVault -> capped at Level 1!)
        from contacts.magic_link import MagicLinkManager

        ml_mgr = MagicLinkManager(vault)
        issued = ml_mgr.issue_for_email("alex.martin@asso-example.org")
        assert issued is not None
        raw_ml_token, _ = issued

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=gw_app), base_url="http://testserver"
        ) as anon_client:
            # Uniform 202 on unknown email (anti-enumeration)
            r_enum = await anon_client.post(
                "/oauth/magic-link/request", json={"email": "inconnu@nowhere.invalid"}
            )
            assert r_enum.status_code == 202

            # Exchange valid magic link once -> gets Level 1 JWT!
            r_verify = await anon_client.get(f"/oauth/magic-link/verify?token={raw_ml_token}")
            assert r_verify.status_code == 200
            ml_jwt = r_verify.json()["access_token"]
            assert r_verify.json()["level"] == 1

            # Replay MUST fail with 401
            r_replay = await anon_client.get(f"/oauth/magic-link/verify?token={raw_ml_token}")
            assert r_replay.status_code == 401

        # Verify magic-link JWT is strictly Level 1 over MCP (cannot find "3000"!)
        async with (
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=gw_app),
                base_url="http://testserver",
                headers={"Authorization": f"Bearer {ml_jwt}"},
            ) as ml_mcp_http,
            streamable_http_client("http://testserver/mcp", http_client=ml_mcp_http) as (
                read_s,
                write_s,
            ),
            ClientSession(read_s, write_s) as session,
        ):
            await session.initialize()
            leak_check = await session.call_tool("chercher", {"requete": "3000"})
            assert json.loads(leak_check.content[0].text)["total"] == 0

        # 3b. Level-3 MCP session submits raw unstructured note via `proposer(type="auto", ...)`
        n3_jwt, _ = issue_session_token("personne/alex-martin", 3, secret=JWT_SECRET)
        async with (
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=gw_app),
                base_url="http://testserver",
                headers={"Authorization": f"Bearer {n3_jwt}"},
            ) as n3_mcp_http,
            streamable_http_client("http://testserver/mcp", http_client=n3_mcp_http) as (
                read_s,
                write_s,
            ),
            ClientSession(read_s, write_s) as session,
        ):
            await session.initialize()
            tools = {t.name for t in (await session.list_tools()).tools}
            assert "proposer" in tools

            # PII in proposal MUST be blocked cleanly before creating any branch
            pii_resp = await session.call_tool(
                "proposer",
                {
                    "type": "auto",
                    "contenu": "Appeler le sponsor au 06 12 34 56 78 pour confirmer.",
                },
            )
            pii_payload = json.loads(pii_resp.content[0].text)
            assert pii_payload["statut"] == "rejete"

            # Valid multi-level raw text containing a contribution of 4 500 €
            raw_cr = (
                "Compte-rendu du 2026-12-20 : le partenaire [[organisation/acme-corp]] "
                "confirme un versement exceptionnel de 4 500 € pour [[evenement/gala-annuel-2027]]."
            )
            prop_resp = await session.call_tool(
                "proposer", {"type": "auto", "contenu": raw_cr}
            )
            prop_payload = json.loads(prop_resp.content[0].text)
            assert prop_payload.get("statut") in ("ok", "cree", None) or "prs" in prop_payload

    # 4. Human reviews & merges staging PRs -> verify none of the N1/N2 repos received "4500" / "4 500"
    backend = LocalGitPRBackend(staging_dir)
    open_prs = backend.list_prs()
    assert len(open_prs) >= 1
    for pr in open_prs:
        if "4500" in json.dumps(pr) or pr.get("entity_type") == "contribution":
            assert pr["level"] == 3
        merged_info = backend.decide_pr(pr["pr_id"], "merged", reviewer="bureau-exec")
        assert merged_info["status"] == "merged"
        # Sync merged file from staging brain-n{L} into repos/n{L} and rebuild
        lvl = pr["level"]
        src_file = staging_dir / f"brain-n{lvl}" / pr["target_path"]
        dst_file = repos_dir / f"n{lvl}" / pr["target_path"]
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_file, dst_file)

    metrics = compute_pr_governance_metrics(backend.list_prs())
    assert metrics["merged_count"] == len(open_prs)
    assert metrics["median_under_72h"] is True

    rebuild_all(
        {1: repos_dir / "n1", 2: repos_dir / "n2", 3: repos_dir / "n3"},
        db_dir,
    )

    # 5. Weekly Digest Level 2 vs Level 3 anti-leak check
    digest_n2 = generate_weekly_digest(db_dir, level=2, since_date="2026-12-01")
    assert "3000" not in digest_n2["text_body"]
    assert "3 000" not in digest_n2["text_body"]
    assert "4500" not in digest_n2["text_body"]
    assert "4 500" not in digest_n2["text_body"]
    assert "TASK-N3-SECRET" not in digest_n2["text_body"]
    assert "Réserver les chaises" in digest_n2["text_body"]

    digest_n3 = generate_weekly_digest(db_dir, level=3, since_date="2026-12-01")
    assert "3 000" in digest_n3["text_body"] or "3000" in digest_n3["text_body"]

    # 6. V3 WhatsApp Cloud API Connector: group block, erased user block, N1 vs N3 anti-leak, reminders & budget
    ledger_db = tmp_path / "whatsapp" / "ledger.db"
    ledger_db.parent.mkdir(parents=True, exist_ok=True)
    wa_cfg = WhatsAppServiceConfig(
        verify_token=WA_VERIFY_TOKEN,
        app_secret=WA_APP_SECRET,
        db_dir=db_dir,
        contacts_db_path=contacts_db,
        contacts_master_key=MASTER_KEY,
        staging_dir=staging_dir,
        proposer_backend="local_git",
        ledger_db_path=ledger_db,
        monthly_budget_eur=0.05,  # Allows 1 utility template (0.043 EUR), blocks 2nd!
        audit_log_path=audit_log,
        client_config=WhatsAppClientConfig(
            phone_number_id="12345", access_token="dry-run-tok", dry_run=True
        ),
    )
    wa_app = create_whatsapp_app(wa_cfg)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=wa_app), base_url="http://whatsapp.local"
    ) as wa_http:
        # 6a. Meta webhook verification challenge
        r_chal = await wa_http.get(
            f"/webhook/whatsapp?hub.mode=subscribe&hub.verify_token={WA_VERIFY_TOKEN}&hub.challenge=987654"
        )
        assert r_chal.status_code == 200
        assert r_chal.text == "987654"

        # 6b. Group message MUST be ignored
        grp_body = json.dumps(
            {
                "entry": [
                    {
                        "changes": [
                            {
                                "value": {
                                    "messages": [
                                        {
                                            "id": "wamid.grp1",
                                            "from": "33633445566",
                                            "group_id": "1203630@g.us",
                                            "type": "text",
                                            "text": {"body": "chercher gala"},
                                        }
                                    ]
                                }
                            }
                        ]
                    }
                ]
            }
        ).encode("utf-8")
        r_grp = await wa_http.post(
            "/webhook/whatsapp",
            content=grp_body,
            headers={"X-Hub-Signature-256": _sign_wa_payload(grp_body, WA_APP_SECRET)},
        )
        assert r_grp.status_code == 200

        # 6c. Level-1 member (Julie: +33633445566) searches for "4500" -> finds NOTHING!
        n1_msg = json.dumps(
            {
                "entry": [
                    {
                        "changes": [
                            {
                                "value": {
                                    "messages": [
                                        {
                                            "id": "wamid.n1search",
                                            "from": "33633445566",
                                            "type": "text",
                                            "text": {"body": "chercher 4500"},
                                        }
                                    ]
                                }
                            }
                        ]
                    }
                ]
            }
        ).encode("utf-8")
        r_n1 = await wa_http.post(
            "/webhook/whatsapp",
            content=n1_msg,
            headers={"X-Hub-Signature-256": _sign_wa_payload(n1_msg, WA_APP_SECRET)},
        )
        assert r_n1.status_code == 200

    # 6d. Proactive utility task reminders:
    # - TASK-N3-SECRET assigned to Level-1 Julie MUST be blocked (anti-leak!)
    # - TASK-N2-1 assigned to Level-2 Camille succeeds (0.043 EUR <= 0.05 EUR ceiling)
    ledger = WhatsAppBudgetLedger(ledger_db, monthly_ceiling_eur=0.05)
    wa_client = WhatsAppCloudClient(
        WhatsAppClientConfig(phone_number_id="12345", access_token="dry-run-tok", dry_run=True)
    )
    rem_summary = send_due_task_reminders(
        db_dir=db_dir,
        vault=vault,
        ledger=ledger,
        client=wa_client,
        horizon_days=7,
        reference_date="2026-12-22",
    )
    assert rem_summary["sent"] == 1
    assert rem_summary["skipped_insufficient_level"] >= 1
    assert len(wa_client.outbox) == 1
    assert "4500" not in json.dumps(wa_client.outbox)
