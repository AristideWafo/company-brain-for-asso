"""Encrypted SQLite vault for personal member coordinates (RGPD-isolated from Git)."""

from __future__ import annotations

import os
import re
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidTag

from contacts.crypto import (
    blind_index,
    decrypt_payload,
    derive_subkeys,
    encrypt_payload,
    normalize_e164_phone,
    normalize_email,
)

PERSON_ID_RE = re.compile(r"^personne/[a-z0-9][a-z0-9-]*$")
VALID_LEVELS = (1, 2, 3)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS contacts (
    person_id TEXT PRIMARY KEY,
    level INTEGER NOT NULL CHECK(level IN (1, 2, 3)),
    email_hmac TEXT UNIQUE,
    whatsapp_hmac TEXT UNIQUE,
    digest_opt_in INTEGER NOT NULL,
    whatsapp_opt_in INTEGER NOT NULL,
    ciphertext BLOB NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS erasure_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    person_id_sha256 TEXT NOT NULL,
    erased_at TEXT NOT NULL,
    reason TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS magic_links (
    token_sha256 TEXT PRIMARY KEY,
    person_id TEXT NOT NULL,
    issued_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    used_at INTEGER
);

CREATE INDEX IF NOT EXISTS idx_magic_links_person_id ON magic_links(person_id);
"""


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _validate_person_id(person_id: str) -> str:
    if not isinstance(person_id, str) or not PERSON_ID_RE.fullmatch(person_id):
        raise ValueError(
            f"Invalid person_id {person_id!r}: must match ^personne/[a-z0-9][a-z0-9-]*$."
        )
    return person_id


def _validate_level(level: int) -> int:
    if isinstance(level, bool) or level not in VALID_LEVELS:
        raise ValueError(f"Invalid level {level!r}: must be 1, 2, or 3.")
    return int(level)


def _clean_optional_text(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"Expected string or None, got {type(value).__name__}.")
    stripped = value.strip()
    return stripped or None


@dataclass(slots=True)
class ContactRecord:
    """Decrypted contact record bound to a ``personne/<slug>`` entity ID."""

    person_id: str
    level: int
    email: str | None = None
    whatsapp_phone: str | None = None
    full_name: str | None = None
    digest_opt_in: bool = True
    whatsapp_opt_in: bool = False
    consent_at: str = ""
    consent_source: str = "adhesion"
    updated_at: str = ""

    def __post_init__(self) -> None:
        _validate_person_id(self.person_id)
        _validate_level(self.level)
        if not self.consent_at:
            self.consent_at = _utc_now_iso()
        if not isinstance(self.digest_opt_in, bool):
            raise TypeError("digest_opt_in must be a boolean.")
        if not isinstance(self.whatsapp_opt_in, bool):
            raise TypeError("whatsapp_opt_in must be a boolean.")
        if not isinstance(self.consent_source, str) or not self.consent_source.strip():
            raise ValueError("consent_source must be a non-empty string.")
        self.consent_source = self.consent_source.strip()


class ContactsVault:
    """SQLite-backed contacts vault encrypting all PII with AES-256-GCM."""

    def __init__(
        self,
        db_path: Path | str,
        master_key: str,
        *,
        read_only: bool = False,
    ) -> None:
        self._enc_key, self._idx_key = derive_subkeys(master_key)
        self.read_only = bool(read_only)
        self._is_memory = str(db_path) == ":memory:"
        self.db_path = Path(db_path) if not self._is_memory else Path(":memory:")
        self._memory_conn: sqlite3.Connection | None = None

        if self.read_only:
            if self._is_memory:
                self._memory_conn = self._open_raw_connection()
            elif not self.db_path.exists():
                raise FileNotFoundError(f"Contacts database not found: {self.db_path}")
            return

        if self._is_memory:
            self._memory_conn = self._open_raw_connection()
            self._memory_conn.executescript(_SCHEMA_SQL)
        else:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            with self._connect() as conn:
                conn.executescript(_SCHEMA_SQL)
            try:
                os.chmod(self.db_path, 0o600)
            except OSError:
                pass

    def _require_writable(self) -> None:
        if self.read_only:
            raise PermissionError("ContactsVault is opened in read-only mode")

    def _open_raw_connection(self) -> sqlite3.Connection:
        if self.read_only:
            if self._is_memory:
                conn = sqlite3.connect(":memory:", timeout=10.0, isolation_level=None)
            else:
                conn = sqlite3.connect(
                    f"{self.db_path.resolve().as_uri()}?mode=ro",
                    uri=True,
                    timeout=10.0,
                    isolation_level=None,
                )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON;")
            return conn

        target = ":memory:" if self._is_memory else str(self.db_path)
        conn = sqlite3.connect(target, timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA secure_delete = ON;")
        if not self._is_memory:
            # Keep single-file rollback journal mode so VACUUM wipes freed pages
            # with no residual WAL file holding superseded ciphertext.
            conn.execute("PRAGMA journal_mode = DELETE;")
        return conn

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        if self._is_memory:
            assert self._memory_conn is not None
            yield self._memory_conn
            return

        conn = self._open_raw_connection()
        try:
            yield conn
        finally:
            conn.close()

    def close(self) -> None:
        """Close the persistent connection when using an in-memory vault."""
        if self._memory_conn is not None:
            self._memory_conn.close()
            self._memory_conn = None

    def _row_to_record(self, row: sqlite3.Row) -> ContactRecord:
        person_id = str(row["person_id"])
        row_level = int(row["level"])
        row_digest_opt_in = bool(row["digest_opt_in"])
        row_whatsapp_opt_in = bool(row["whatsapp_opt_in"])

        payload = decrypt_payload(self._enc_key, bytes(row["ciphertext"]), aad=person_id)
        payload_level = payload.get("level")
        payload_digest_opt_in = payload.get("digest_opt_in")
        payload_whatsapp_opt_in = payload.get("whatsapp_opt_in")
        if (
            isinstance(payload_level, bool)
            or payload_level != row_level
            or not isinstance(payload_digest_opt_in, bool)
            or payload_digest_opt_in != row_digest_opt_in
            or not isinstance(payload_whatsapp_opt_in, bool)
            or payload_whatsapp_opt_in != row_whatsapp_opt_in
        ):
            raise InvalidTag(
                "Contact row metadata does not match authenticated encrypted payload."
            )

        return ContactRecord(
            person_id=person_id,
            level=row_level,
            email=payload.get("email"),
            whatsapp_phone=payload.get("whatsapp_phone"),
            full_name=payload.get("full_name"),
            digest_opt_in=row_digest_opt_in,
            whatsapp_opt_in=row_whatsapp_opt_in,
            consent_at=str(payload.get("consent_at") or ""),
            consent_source=str(payload.get("consent_source") or "adhesion"),
            updated_at=str(row["updated_at"]),
        )

    def upsert(self, record: ContactRecord) -> ContactRecord:
        """Insert or update a contact record, encrypting all PII before storage."""
        self._require_writable()
        person_id = _validate_person_id(record.person_id)
        level = _validate_level(record.level)

        raw_email = _clean_optional_text(record.email)
        email = normalize_email(raw_email) if raw_email is not None else None
        email_hmac = blind_index(self._idx_key, "email", email) if email is not None else None

        raw_phone = _clean_optional_text(record.whatsapp_phone)
        whatsapp_phone = normalize_e164_phone(raw_phone) if raw_phone is not None else None
        whatsapp_hmac = (
            blind_index(self._idx_key, "whatsapp", whatsapp_phone)
            if whatsapp_phone is not None
            else None
        )

        full_name = _clean_optional_text(record.full_name)
        consent_at = _clean_optional_text(record.consent_at) or _utc_now_iso()
        consent_source = _clean_optional_text(record.consent_source) or "adhesion"
        updated_at = _utc_now_iso()

        stored = ContactRecord(
            person_id=person_id,
            level=level,
            email=email,
            whatsapp_phone=whatsapp_phone,
            full_name=full_name,
            digest_opt_in=bool(record.digest_opt_in),
            whatsapp_opt_in=bool(record.whatsapp_opt_in),
            consent_at=consent_at,
            consent_source=consent_source,
            updated_at=updated_at,
        )

        payload: dict[str, Any] = {
            "email": stored.email,
            "whatsapp_phone": stored.whatsapp_phone,
            "full_name": stored.full_name,
            "consent_at": stored.consent_at,
            "consent_source": stored.consent_source,
            "digest_opt_in": stored.digest_opt_in,
            "whatsapp_opt_in": stored.whatsapp_opt_in,
            "level": stored.level,
            "updated_at": stored.updated_at,
        }
        ciphertext = encrypt_payload(self._enc_key, payload, aad=stored.person_id)

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    INSERT INTO contacts (
                        person_id,
                        level,
                        email_hmac,
                        whatsapp_hmac,
                        digest_opt_in,
                        whatsapp_opt_in,
                        ciphertext,
                        updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(person_id) DO UPDATE SET
                        level = excluded.level,
                        email_hmac = excluded.email_hmac,
                        whatsapp_hmac = excluded.whatsapp_hmac,
                        digest_opt_in = excluded.digest_opt_in,
                        whatsapp_opt_in = excluded.whatsapp_opt_in,
                        ciphertext = excluded.ciphertext,
                        updated_at = excluded.updated_at
                    """,
                    (
                        stored.person_id,
                        stored.level,
                        email_hmac,
                        whatsapp_hmac,
                        int(stored.digest_opt_in),
                        int(stored.whatsapp_opt_in),
                        sqlite3.Binary(ciphertext),
                        stored.updated_at,
                    ),
                )
                conn.execute("COMMIT;")
            except sqlite3.IntegrityError as exc:
                conn.execute("ROLLBACK;")
                raise ValueError(
                    "Email or WhatsApp number is already bound to another contact."
                ) from exc
            except Exception:
                conn.execute("ROLLBACK;")
                raise

        return stored

    def get_by_person_id(self, person_id: str) -> ContactRecord | None:
        """Look up a contact by ``personne/<slug>`` ID."""
        _validate_person_id(person_id)
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT person_id, level, digest_opt_in, whatsapp_opt_in, ciphertext, updated_at
                FROM contacts
                WHERE person_id = ?
                """,
                (person_id,),
            ).fetchone()
        return self._row_to_record(row) if row is not None else None

    def get_by_email(self, email: str) -> ContactRecord | None:
        """Look up a contact via its HMAC-SHA256 email blind index."""
        normalized = normalize_email(email)
        digest = blind_index(self._idx_key, "email", normalized)
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT person_id, level, digest_opt_in, whatsapp_opt_in, ciphertext, updated_at
                FROM contacts
                WHERE email_hmac = ?
                """,
                (digest,),
            ).fetchone()
        return self._row_to_record(row) if row is not None else None

    def get_by_whatsapp(self, phone: str) -> ContactRecord | None:
        """Look up a contact via its HMAC-SHA256 E.164 WhatsApp blind index."""
        normalized = normalize_e164_phone(phone)
        digest = blind_index(self._idx_key, "whatsapp", normalized)
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT person_id, level, digest_opt_in, whatsapp_opt_in, ciphertext, updated_at
                FROM contacts
                WHERE whatsapp_hmac = ?
                """,
                (digest,),
            ).fetchone()
        return self._row_to_record(row) if row is not None else None

    def list_all(self) -> list[ContactRecord]:
        """Return all decrypted contacts ordered by ``person_id``."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT person_id, level, digest_opt_in, whatsapp_opt_in, ciphertext, updated_at
                FROM contacts
                ORDER BY person_id ASC
                """
            ).fetchall()
        return [self._row_to_record(row) for row in rows]

    def list_digest_recipients(self, target_level: int) -> list[ContactRecord]:
        """Return contacts eligible for a digest at ``target_level``.

        A contact is eligible when ``level >= target_level``, ``digest_opt_in`` is
        true, and a non-empty email address is present.
        """
        level = _validate_level(target_level)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT person_id, level, digest_opt_in, whatsapp_opt_in, ciphertext, updated_at
                FROM contacts
                WHERE level >= ? AND digest_opt_in = 1
                ORDER BY person_id ASC
                """,
                (level,),
            ).fetchall()

        recipients: list[ContactRecord] = []
        for row in rows:
            record = self._row_to_record(row)
            if record.email and record.email.strip():
                recipients.append(record)
        return recipients

    def erase(self, person_id: str, reason: str = "rgpd_request") -> dict[str, Any]:
        """Erase a contact and its magic links, log an anonymized receipt, and VACUUM."""
        self._require_writable()
        _validate_person_id(person_id)
        clean_reason = reason.strip() if isinstance(reason, str) else ""
        if not clean_reason:
            clean_reason = "rgpd_request"

        # Keyed HMAC receipt prevents offline dictionary guessing of personne/<slug> IDs.
        receipt_sha256 = blind_index(self._idx_key, "erasure", person_id)
        erased_at = _utc_now_iso()

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                cur = conn.execute("DELETE FROM contacts WHERE person_id = ?", (person_id,))
                existed = cur.rowcount > 0
                conn.execute("DELETE FROM magic_links WHERE person_id = ?", (person_id,))
                conn.execute(
                    """
                    INSERT INTO erasure_log (person_id_sha256, erased_at, reason)
                    VALUES (?, ?, ?)
                    """,
                    (receipt_sha256, erased_at, clean_reason),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

            # Run VACUUM outside any transaction so freed SQLite pages are purged from disk.
            conn.execute("VACUUM;")

        return {
            "erased": existed,
            "receipt_sha256": receipt_sha256,
            "erased_at": erased_at,
        }

    def store_magic_link(
        self,
        *,
        token_sha256: str,
        person_id: str,
        issued_at: int,
        expires_at: int,
    ) -> None:
        """Persist a hashed single-use magic-link token."""
        self._require_writable()
        _validate_person_id(person_id)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    INSERT INTO magic_links (token_sha256, person_id, issued_at, expires_at, used_at)
                    VALUES (?, ?, ?, ?, NULL)
                    """,
                    (token_sha256, person_id, int(issued_at), int(expires_at)),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def prune_magic_links(self, now: int | None = None) -> int:
        """Delete expired or already-used magic-link rows and return deleted count."""
        self._require_writable()
        cutoff = int(time.time()) if now is None else int(now)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                cur = conn.execute(
                    "DELETE FROM magic_links WHERE expires_at < ? OR used_at IS NOT NULL",
                    (cutoff,),
                )
                deleted = max(cur.rowcount, 0)
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        return deleted

    def magic_link_stats_for_person(
        self,
        person_id: str,
        *,
        now: int,
    ) -> tuple[int, int | None]:
        """Return ``(active_count, latest_issued_at)`` for unexpired unused magic links."""
        _validate_person_id(person_id)
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS active_count, MAX(issued_at) AS latest_issued_at
                FROM magic_links
                WHERE person_id = ? AND used_at IS NULL AND expires_at >= ?
                """,
                (person_id, int(now)),
            ).fetchone()
        assert row is not None
        latest = int(row["latest_issued_at"]) if row["latest_issued_at"] is not None else None
        return int(row["active_count"]), latest

    def consume_magic_link(self, *, token_sha256: str, now: int) -> str | None:
        """Atomically consume a valid, unexpired, unused magic link and return ``person_id``."""
        self._require_writable()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                cur = conn.execute(
                    """
                    UPDATE magic_links
                    SET used_at = ?
                    WHERE token_sha256 = ? AND used_at IS NULL AND expires_at >= ?
                    """,
                    (int(now), token_sha256, int(now)),
                )
                if cur.rowcount != 1:
                    conn.execute("ROLLBACK;")
                    return None
                row = conn.execute(
                    "SELECT person_id FROM magic_links WHERE token_sha256 = ?",
                    (token_sha256,),
                ).fetchone()
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

        return str(row["person_id"]) if row is not None else None
