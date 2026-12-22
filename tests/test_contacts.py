"""Automated tests for contacts vault cryptography, storage, magic links, and CLI."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography.exceptions import InvalidTag

from contacts.cli import main as cli_main
from contacts.crypto import (
    blind_index,
    decrypt_payload,
    derive_subkeys,
    encrypt_payload,
    normalize_e164_phone,
    normalize_email,
    validate_master_key,
)
from contacts.magic_link import MagicLinkError, MagicLinkManager
from contacts.store import ContactRecord, ContactsVault

VALID_KEY = "unit-test-master-key-with-more-than-32-utf8-bytes!"
OTHER_KEY = "another-unit-test-master-key-over-32-utf8-bytes!!"


class TestCryptoPrimitives:
    @pytest.mark.parametrize(
        "bad_key",
        [
            "",
            "   ",
            "too-short-key",
            "a" * 31,
            "CHANGE_ME_" + "x" * 40,
            "  change_me_placeholder_long_enough_to_pass_length",
        ],
    )
    def test_validate_master_key_fails_closed(self, bad_key: str) -> None:
        with pytest.raises(ValueError):
            validate_master_key(bad_key)

    def test_validate_master_key_counts_utf8_bytes(self) -> None:
        # 16 euro signs = 48 UTF-8 bytes (>= 32 bytes).
        assert len(validate_master_key("€" * 16)) == 48

    def test_derive_subkeys_are_domain_separated_and_deterministic(self) -> None:
        enc_1, idx_1 = derive_subkeys(VALID_KEY)
        enc_2, idx_2 = derive_subkeys(VALID_KEY)
        enc_other, idx_other = derive_subkeys(OTHER_KEY)

        assert len(enc_1) == 32
        assert len(idx_1) == 32
        assert enc_1 != idx_1
        assert (enc_1, idx_1) == (enc_2, idx_2)
        assert enc_1 != enc_other
        assert idx_1 != idx_other

    def test_encrypt_decrypt_round_trip_and_tamper_detection(self) -> None:
        enc_key, _ = derive_subkeys(VALID_KEY)
        other_enc_key, _ = derive_subkeys(OTHER_KEY)
        payload = {"email": "alex@example.org", "full_name": "Alex Martin"}

        blob_1 = encrypt_payload(enc_key, payload, aad="personne/alex-martin")
        blob_2 = encrypt_payload(enc_key, payload, aad="personne/alex-martin")
        assert blob_1 != blob_2  # Random 96-bit nonce per encryption.
        assert decrypt_payload(enc_key, blob_1, aad="personne/alex-martin") == payload

        with pytest.raises(InvalidTag):
            decrypt_payload(enc_key, blob_1, aad="personne/other-member")

        with pytest.raises(InvalidTag):
            decrypt_payload(other_enc_key, blob_1, aad="personne/alex-martin")

        tampered = bytearray(blob_1)
        tampered[-1] ^= 0x01
        with pytest.raises(InvalidTag):
            decrypt_payload(enc_key, bytes(tampered), aad="personne/alex-martin")

        with pytest.raises(InvalidTag):
            decrypt_payload(enc_key, b"short", aad="personne/alex-martin")

    def test_normalize_email(self) -> None:
        assert normalize_email("  Alex.Martin@Example.ORG ") == "alex.martin@example.org"
        for bad in ("", "no-at.example.org", "a@b@c.org", "@example.org", "a@localhost", "a b@x.org"):
            with pytest.raises(ValueError):
                normalize_email(bad)

    def test_normalize_e164_phone(self) -> None:
        assert normalize_e164_phone("+33 6 12 34 56 78") == "+33612345678"
        assert normalize_e164_phone("00336.12.34.56.78") == "+33612345678"
        assert normalize_e164_phone("06 (12) 34-56-78") == "+33612345678"
        assert normalize_e164_phone("0712345678") == "+33712345678"
        assert normalize_e164_phone("33612345678") == "+33612345678"
        assert normalize_e164_phone("+44 20 7946 0958") == "+442079460958"
        for bad in ("", "0123456789", "061234567", "+0123456789", "abc", "+1234567"):
            with pytest.raises(ValueError):
                normalize_e164_phone(bad)

    def test_blind_index_domain_separation(self) -> None:
        _, idx_key = derive_subkeys(VALID_KEY)
        assert blind_index(idx_key, "email", "same-value") != blind_index(
            idx_key, "whatsapp", "same-value"
        )
        assert len(blind_index(idx_key, "email", "alex@example.org")) == 64


class TestContactsVault:
    def test_record_validation_and_defaults(self) -> None:
        rec = ContactRecord(person_id="personne/alex-martin", level=3)
        assert rec.consent_at  # Defaulted to UTC ISO-8601.
        assert rec.digest_opt_in is True
        assert rec.whatsapp_opt_in is False

        with pytest.raises(ValueError):
            ContactRecord(person_id="alex-martin", level=1)
        with pytest.raises(ValueError):
            ContactRecord(person_id="personne/Alex_Martin", level=1)
        with pytest.raises(ValueError):
            ContactRecord(person_id="personne/alex-martin", level=4)
        with pytest.raises(ValueError):
            ContactRecord(person_id="personne/alex-martin", level=True)  # type: ignore[arg-type]

    def test_upsert_blind_index_lookups_and_zero_plaintext_on_disk(self, tmp_path: Path) -> None:
        db_path = tmp_path / "contacts.db"
        vault = ContactsVault(db_path=db_path, master_key=VALID_KEY)

        saved = vault.upsert(
            ContactRecord(
                person_id="personne/alex-martin",
                level=3,
                email="  Alex@Example.ORG ",
                whatsapp_phone="06 12 34 56 78",
                full_name="Alex Martin",
                digest_opt_in=True,
                whatsapp_opt_in=True,
            )
        )
        assert saved.email == "alex@example.org"
        assert saved.whatsapp_phone == "+33612345678"
        assert stat.S_IMODE(db_path.stat().st_mode) == 0o600

        by_id = vault.get_by_person_id("personne/alex-martin")
        by_email = vault.get_by_email("ALEX@example.org")
        by_wa = vault.get_by_whatsapp("06.12.34.56.78")
        assert by_id == by_email == by_wa
        assert by_id is not None
        assert by_id.full_name == "Alex Martin"
        assert by_id.whatsapp_opt_in is True

        # Updating the same person_id succeeds even with unchanged blind indexes.
        updated = vault.upsert(
            ContactRecord(
                person_id="personne/alex-martin",
                level=2,
                email="alex@example.org",
                whatsapp_phone="0033612345678",
                full_name="Alex Martin",
                digest_opt_in=False,
                whatsapp_opt_in=True,
            )
        )
        assert updated.level == 2
        assert updated.digest_opt_in is False

        # Reusing the same email or WhatsApp for a different person_id fails.
        with pytest.raises(ValueError, match="already bound"):
            vault.upsert(
                ContactRecord(
                    person_id="personne/camille-durand",
                    level=1,
                    email="alex@example.org",
                )
            )
        with pytest.raises(ValueError, match="already bound"):
            vault.upsert(
                ContactRecord(
                    person_id="personne/camille-durand",
                    level=1,
                    whatsapp_phone="+33612345678",
                )
            )

        # Raw SQLite file MUST NOT contain plaintext email, phone, or full name.
        raw_bytes = db_path.read_bytes()
        for forbidden in (
            b"alex@example.org",
            b"Alex@Example.ORG",
            b"612345678",
            b"+33612345678",
            b"Alex Martin",
        ):
            assert forbidden not in raw_bytes, f"Plaintext leak found in SQLite bytes: {forbidden!r}"

    def test_aad_row_swap_detection(self, tmp_path: Path) -> None:
        db_path = tmp_path / "contacts.db"
        vault = ContactsVault(db_path=db_path, master_key=VALID_KEY)
        vault.upsert(
            ContactRecord(
                person_id="personne/alice-dupont",
                level=1,
                email="alice@example.org",
                full_name="Alice Dupont",
            )
        )
        vault.upsert(
            ContactRecord(
                person_id="personne/bob-leroy",
                level=3,
                email="bob@example.org",
                full_name="Bob Leroy",
            )
        )

        conn = sqlite3.connect(db_path)
        try:
            alice_blob = conn.execute(
                "SELECT ciphertext FROM contacts WHERE person_id = ?",
                ("personne/alice-dupont",),
            ).fetchone()[0]
            conn.execute(
                "UPDATE contacts SET ciphertext = ? WHERE person_id = ?",
                (alice_blob, "personne/bob-leroy"),
            )
            conn.commit()
        finally:
            conn.close()

        with pytest.raises(InvalidTag):
            vault.get_by_person_id("personne/bob-leroy")

    def test_authenticated_column_tamper_detection(self, tmp_path: Path) -> None:
        db_path = tmp_path / "contacts.db"
        vault = ContactsVault(db_path=db_path, master_key=VALID_KEY)
        vault.upsert(
            ContactRecord(
                person_id="personne/alice-dupont",
                level=1,
                email="alice@example.org",
                full_name="Alice Dupont",
                digest_opt_in=True,
                whatsapp_opt_in=False,
            )
        )

        # Level escalation tamper.
        conn = sqlite3.connect(db_path)
        try:
            conn.execute(
                "UPDATE contacts SET level = 3 WHERE person_id = ?",
                ("personne/alice-dupont",),
            )
            conn.commit()
        finally:
            conn.close()
        with pytest.raises(InvalidTag):
            vault.get_by_person_id("personne/alice-dupont")

        # Restore level, tamper digest_opt_in.
        conn = sqlite3.connect(db_path)
        try:
            conn.execute(
                "UPDATE contacts SET level = 1, digest_opt_in = 0 WHERE person_id = ?",
                ("personne/alice-dupont",),
            )
            conn.commit()
        finally:
            conn.close()
        with pytest.raises(InvalidTag):
            vault.get_by_person_id("personne/alice-dupont")

        # Restore digest_opt_in, tamper whatsapp_opt_in.
        conn = sqlite3.connect(db_path)
        try:
            conn.execute(
                "UPDATE contacts SET digest_opt_in = 1, whatsapp_opt_in = 1 WHERE person_id = ?",
                ("personne/alice-dupont",),
            )
            conn.commit()
        finally:
            conn.close()
        with pytest.raises(InvalidTag):
            vault.get_by_person_id("personne/alice-dupont")

    def test_read_only_mode_on_immutable_dir_and_file(self, tmp_path: Path) -> None:
        missing_path = tmp_path / "missing.db"
        with pytest.raises(FileNotFoundError):
            ContactsVault(db_path=missing_path, master_key=VALID_KEY, read_only=True)

        ro_dir = tmp_path / "ro_mount"
        ro_dir.mkdir()
        db_path = ro_dir / "contacts.db"
        rw_vault = ContactsVault(db_path=db_path, master_key=VALID_KEY)
        rw_vault.upsert(
            ContactRecord(
                person_id="personne/ro-member",
                level=2,
                email="ro@example.org",
                whatsapp_phone="+33611223344",
                full_name="RO Member",
            )
        )

        os.chmod(db_path, 0o444)
        os.chmod(ro_dir, 0o555)
        try:
            ro_vault = ContactsVault(db_path=db_path, master_key=VALID_KEY, read_only=True)
            assert ro_vault.get_by_person_id("personne/ro-member") is not None
            assert ro_vault.get_by_email("ro@example.org") is not None
            assert ro_vault.get_by_whatsapp("06 11 22 33 44") is not None
            assert len(ro_vault.list_all()) == 1
            assert len(ro_vault.list_digest_recipients(target_level=2)) == 1

            with pytest.raises(PermissionError):
                ro_vault.upsert(
                    ContactRecord(person_id="personne/new-member", level=1, email="n@example.org")
                )
            with pytest.raises(PermissionError):
                ro_vault.erase("personne/ro-member")
            with pytest.raises(PermissionError):
                ro_vault.store_magic_link(
                    token_sha256="a" * 64,
                    person_id="personne/ro-member",
                    issued_at=100,
                    expires_at=1000,
                )
            with pytest.raises(PermissionError):
                ro_vault.consume_magic_link(token_sha256="a" * 64, now=200)
            with pytest.raises(PermissionError):
                ro_vault.prune_magic_links(now=200)
        finally:
            os.chmod(ro_dir, 0o755)
            os.chmod(db_path, 0o644)

    def test_list_digest_recipients_filtering(self, tmp_path: Path) -> None:
        vault = ContactsVault(db_path=tmp_path / "contacts.db", master_key=VALID_KEY)
        vault.upsert(
            ContactRecord(
                person_id="personne/membre-n1",
                level=1,
                email="n1@example.org",
                digest_opt_in=True,
            )
        )
        vault.upsert(
            ContactRecord(
                person_id="personne/leader-n2",
                level=2,
                email="n2@example.org",
                digest_opt_in=True,
            )
        )
        vault.upsert(
            ContactRecord(
                person_id="personne/leader-optout",
                level=2,
                email="optout@example.org",
                digest_opt_in=False,
            )
        )
        vault.upsert(
            ContactRecord(
                person_id="personne/exec-no-email",
                level=3,
                email=None,
                whatsapp_phone="+33699887766",
                digest_opt_in=True,
            )
        )
        vault.upsert(
            ContactRecord(
                person_id="personne/exec-n3",
                level=3,
                email="n3@example.org",
                digest_opt_in=True,
            )
        )

        level_2_ids = [r.person_id for r in vault.list_digest_recipients(target_level=2)]
        level_3_ids = [r.person_id for r in vault.list_digest_recipients(target_level=3)]
        assert level_2_ids == ["personne/exec-n3", "personne/leader-n2"]
        assert level_3_ids == ["personne/exec-n3"]
        assert len(vault.list_all()) == 5

    def test_erase_wipes_contacts_magic_links_and_raw_bytes_via_vacuum(
        self,
        tmp_path: Path,
    ) -> None:
        db_path = tmp_path / "contacts.db"
        vault = ContactsVault(db_path=db_path, master_key=VALID_KEY)
        vault.upsert(
            ContactRecord(
                person_id="personne/alex-martin",
                level=3,
                email="alex@example.org",
                whatsapp_phone="+33612345678",
                full_name="Alex Martin",
            )
        )
        manager = MagicLinkManager(vault)
        issued = manager.issue_for_email("alex@example.org", now=1_700_000_000)
        assert issued is not None

        receipt = vault.erase("personne/alex-martin", reason="rgpd_request")
        _, idx_key = derive_subkeys(VALID_KEY)
        expected_hash = blind_index(idx_key, "erasure", "personne/alex-martin")
        unsalted_hash = hashlib.sha256(b"personne/alex-martin").hexdigest()
        assert receipt["erased"] is True
        assert receipt["receipt_sha256"] == expected_hash
        assert receipt["receipt_sha256"] != unsalted_hash
        assert receipt["erased_at"]

        assert vault.get_by_person_id("personne/alex-martin") is None
        assert vault.get_by_email("alex@example.org") is None
        assert vault.get_by_whatsapp("+33612345678") is None

        # Verify erasure_log stores only the anonymized SHA-256 hash and no plaintext PII.
        conn = sqlite3.connect(db_path)
        try:
            log_rows = conn.execute(
                "SELECT person_id_sha256, erased_at, reason FROM erasure_log"
            ).fetchall()
            link_rows = conn.execute("SELECT * FROM magic_links").fetchall()
        finally:
            conn.close()
        assert len(log_rows) == 1
        assert log_rows[0][0] == expected_hash
        assert log_rows[0][2] == "rgpd_request"
        assert link_rows == []

        # After VACUUM, neither PII nor deleted person_id remains anywhere in raw DB bytes.
        raw_bytes = db_path.read_bytes()
        for forbidden in (
            b"alex@example.org",
            b"612345678",
            b"+33612345678",
            b"Alex Martin",
            b"personne/alex-martin",
        ):
            assert forbidden not in raw_bytes, f"Residual bytes after VACUUM: {forbidden!r}"

        # No sidecar WAL file left behind.
        assert not Path(f"{db_path}-wal").exists()

        second_receipt = vault.erase("personne/alex-martin")
        assert second_receipt["erased"] is False

    def test_in_memory_vault(self) -> None:
        vault = ContactsVault(db_path=":memory:", master_key=VALID_KEY)
        try:
            vault.upsert(
                ContactRecord(
                    person_id="personne/mem-test",
                    level=1,
                    email="mem@example.org",
                )
            )
            assert vault.get_by_email("mem@example.org") is not None
            assert vault.erase("personne/mem-test")["erased"] is True
            assert vault.list_all() == []
        finally:
            vault.close()


class TestMagicLinkManager:
    def test_issue_consume_replay_and_expiration(self, tmp_path: Path) -> None:
        db_path = tmp_path / "contacts.db"
        vault = ContactsVault(db_path=db_path, master_key=VALID_KEY)
        vault.upsert(
            ContactRecord(
                person_id="personne/camille-durand",
                level=1,
                email="camille@example.org",
                full_name="Camille Durand",
            )
        )
        manager = MagicLinkManager(vault, ttl_seconds=900)

        assert manager.issue_for_email("unknown@example.org", now=1000) is None

        issued = manager.issue_for_email("CAMILLE@example.org", now=1000)
        assert issued is not None
        raw_token, issued_contact = issued
        assert issued_contact.person_id == "personne/camille-durand"

        # Raw token must never be persisted on disk.
        assert raw_token.encode("utf-8") not in db_path.read_bytes()

        # Valid consumption at exact expiry boundary succeeds once.
        consumed = manager.consume(raw_token, now=1900)
        assert consumed.person_id == "personne/camille-durand"

        # Single-use replay is rejected.
        with pytest.raises(MagicLinkError):
            manager.consume(raw_token, now=1900)

        # Expired token is rejected.
        issued_exp = manager.issue_for_email("camille@example.org", now=2000)
        assert issued_exp is not None
        expired_token, _ = issued_exp
        with pytest.raises(MagicLinkError):
            manager.consume(expired_token, now=2901)

        # Invalid/empty token rejected.
        with pytest.raises(MagicLinkError):
            manager.consume("", now=2000)
        with pytest.raises(MagicLinkError):
            manager.consume("not-a-real-token", now=2000)

    def test_consume_after_erasure_rejected(self, tmp_path: Path) -> None:
        vault = ContactsVault(db_path=tmp_path / "contacts.db", master_key=VALID_KEY)
        vault.upsert(
            ContactRecord(
                person_id="personne/erased-user",
                level=1,
                email="erased@example.org",
            )
        )
        manager = MagicLinkManager(vault)
        issued = manager.issue_for_email("erased@example.org", now=5000)
        assert issued is not None
        token, _ = issued

        vault.erase("personne/erased-user")
        with pytest.raises(MagicLinkError):
            manager.consume(token, now=5010)

    def test_consume_orphaned_link_rejected(self, tmp_path: Path) -> None:
        db_path = tmp_path / "contacts.db"
        vault = ContactsVault(db_path=db_path, master_key=VALID_KEY)
        vault.upsert(
            ContactRecord(
                person_id="personne/orphan-user",
                level=1,
                email="orphan@example.org",
            )
        )
        manager = MagicLinkManager(vault)
        issued = manager.issue_for_email("orphan@example.org", now=6000)
        assert issued is not None
        token, _ = issued

        # Simulate deleting the contact row directly without purging magic_links.
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("DELETE FROM contacts WHERE person_id = ?", ("personne/orphan-user",))
            conn.commit()
        finally:
            conn.close()

        with pytest.raises(MagicLinkError):
            manager.consume(token, now=6010)

    def test_invalid_ttl_rejected(self, tmp_path: Path) -> None:
        vault = ContactsVault(db_path=tmp_path / "contacts.db", master_key=VALID_KEY)
        with pytest.raises(ValueError):
            MagicLinkManager(vault, ttl_seconds=0)
        with pytest.raises(ValueError):
            MagicLinkManager(vault, ttl_seconds=-10)
        with pytest.raises(ValueError):
            MagicLinkManager(vault, ttl_seconds=True)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            MagicLinkManager(vault, cooldown_seconds=-1)
        with pytest.raises(ValueError):
            MagicLinkManager(vault, cooldown_seconds=True)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            MagicLinkManager(vault, max_active_per_person=0)

    def test_magic_link_pruning_cooldown_and_active_cap(self, tmp_path: Path) -> None:
        db_path = tmp_path / "contacts.db"
        vault = ContactsVault(db_path=db_path, master_key=VALID_KEY)
        vault.upsert(
            ContactRecord(
                person_id="personne/prune-user",
                level=1,
                email="prune@example.org",
            )
        )

        # Cooldown blocks rapid re-issuance while returning None uniformly.
        cd_mgr = MagicLinkManager(vault, ttl_seconds=900, cooldown_seconds=30)
        first = cd_mgr.issue_for_email("prune@example.org", now=1000)
        assert first is not None
        assert cd_mgr.issue_for_email("prune@example.org", now=1029) is None
        second = cd_mgr.issue_for_email("prune@example.org", now=1030)
        assert second is not None

        # Consuming one marks it used; issuing at +1950 prunes both used and expired rows.
        cd_mgr.consume(first[0], now=1040)
        third = cd_mgr.issue_for_email("prune@example.org", now=1950)
        assert third is not None
        conn = sqlite3.connect(db_path)
        try:
            remaining = conn.execute("SELECT COUNT(*) FROM magic_links").fetchone()[0]
        finally:
            conn.close()
        assert remaining == 1

        # Active cap prevents unbounded magic_links growth even with cooldown_seconds=0.
        cap_mgr = MagicLinkManager(
            vault,
            ttl_seconds=900,
            cooldown_seconds=0,
            max_active_per_person=5,
        )
        for offset in range(4):
            assert cap_mgr.issue_for_email("prune@example.org", now=1950 + offset) is not None
        assert cap_mgr.issue_for_email("prune@example.org", now=1955) is None


class TestCLI:
    def test_cli_end_to_end_via_entrypoint(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        db_path = tmp_path / "cli_contacts.db"
        monkeypatch.setenv("BRAIN_CONTACTS_MASTER_KEY", VALID_KEY)
        monkeypatch.setenv("BRAIN_CONTACTS_DB", str(db_path))

        rc = cli_main(
            [
                "upsert",
                "--id",
                "personne/alex-martin",
                "--level",
                "3",
                "--email",
                "alex@example.org",
                "--whatsapp",
                "+33612345678",
                "--name",
                "Alex Martin",
                "--digest-opt-in",
                "--whatsapp-opt-in",
                "--json",
            ]
        )
        assert rc == 0
        upserted = json.loads(capsys.readouterr().out)
        assert upserted["person_id"] == "personne/alex-martin"
        assert upserted["level"] == 3
        assert upserted["digest_opt_in"] is True
        assert upserted["whatsapp_opt_in"] is True

        # --db works after subcommand and lookups work by id/email/whatsapp.
        rc = cli_main(["get", "--db", str(db_path), "--email", "ALEX@example.org", "--json"])
        assert rc == 0
        assert json.loads(capsys.readouterr().out)["person_id"] == "personne/alex-martin"

        rc = cli_main(["--db", str(db_path), "get", "--whatsapp", "06 12 34 56 78", "--json"])
        assert rc == 0
        assert json.loads(capsys.readouterr().out)["full_name"] == "Alex Martin"

        rc = cli_main(["list", "--json"])
        assert rc == 0
        assert len(json.loads(capsys.readouterr().out)) == 1

        rc = cli_main(["erase", "--id", "personne/alex-martin", "--reason", "rgpd_request", "--json"])
        assert rc == 0
        receipt = json.loads(capsys.readouterr().out)
        assert receipt["erased"] is True
        _, idx_key = derive_subkeys(VALID_KEY)
        assert receipt["receipt_sha256"] == blind_index(idx_key, "erasure", "personne/alex-martin")
        assert receipt["receipt_sha256"] != hashlib.sha256(b"personne/alex-martin").hexdigest()

        rc = cli_main(["get", "--id", "personne/alex-martin"])
        assert rc == 1
        assert "Contact not found" in capsys.readouterr().err

        assert b"alex@example.org" not in db_path.read_bytes()
        assert b"612345678" not in db_path.read_bytes()
        assert b"Alex Martin" not in db_path.read_bytes()

    def test_cli_subprocess_and_missing_key_fail_closed(self, tmp_path: Path) -> None:
        db_path = tmp_path / "sub_contacts.db"
        env_bad = {**os.environ, "BRAIN_CONTACTS_MASTER_KEY": "CHANGE_ME_bad_key"}
        proc_bad = subprocess.run(
            [sys.executable, "-m", "contacts.cli", "--db", str(db_path), "list"],
            env=env_bad,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_bad.returncode == 1
        assert "CHANGE_ME" in proc_bad.stderr
        assert "CHANGE_ME_bad_key" not in proc_bad.stderr

        env_missing = {k: v for k, v in os.environ.items() if k != "BRAIN_CONTACTS_MASTER_KEY"}
        proc_missing = subprocess.run(
            [sys.executable, "-m", "contacts.cli", "--db", str(db_path), "list"],
            env=env_missing,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_missing.returncode == 1
        assert "BRAIN_CONTACTS_MASTER_KEY" in proc_missing.stderr

        env_ok = {
            **os.environ,
            "BRAIN_CONTACTS_MASTER_KEY": VALID_KEY,
            "BRAIN_CONTACTS_DB": str(db_path),
        }
        proc_up = subprocess.run(
            [
                sys.executable,
                "-m",
                "contacts.cli",
                "upsert",
                "--id",
                "personne/sam-noel",
                "--level",
                "1",
                "--email",
                "sam@example.org",
                "--no-digest-opt-in",
            ],
            env=env_ok,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_up.returncode == 0
        assert "digest=0" in proc_up.stdout
        assert "personne/sam-noel" in proc_up.stdout
