"""Monthly SQLite cost ledger, idempotency store, and budget circuit breaker for WhatsApp."""

from __future__ import annotations

import hashlib
import math
import os
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

MsgKind = Literal["service", "utility_template"]

_MONTH_KEY_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_VALID_MSG_KINDS: frozenset[str] = frozenset({"service", "utility_template"})

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS whatsapp_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    month_key TEXT NOT NULL,
    msg_kind TEXT NOT NULL CHECK(msg_kind IN ('service', 'utility_template')),
    cost_eur REAL NOT NULL,
    person_id_sha256 TEXT NOT NULL,
    meta_msg_id TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_whatsapp_usage_month_kind
    ON whatsapp_usage(month_key, msg_kind);

CREATE TABLE IF NOT EXISTS processed_inbound (
    inbound_msg_id TEXT PRIMARY KEY,
    processed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sent_reminders (
    reminder_key TEXT PRIMARY KEY,
    sent_at TEXT NOT NULL
);
"""


class BudgetExceededError(Exception):
    """Raised when sending a WhatsApp message would exceed the monthly EUR ceiling."""


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _current_month_key() -> str:
    return datetime.now(UTC).strftime("%Y-%m")


def _validate_month_key(month_key: str | None) -> str:
    if month_key is None:
        return _current_month_key()
    cleaned = month_key.strip()
    if not _MONTH_KEY_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid month_key {month_key!r}; expected YYYY-MM.")
    return cleaned


def _validate_finite_float(value: float, name: str, *, allow_negative: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a number.")
    as_float = float(value)
    if not math.isfinite(as_float):
        raise ValueError(f"{name} must be finite.")
    if not allow_negative and as_float < 0:
        raise ValueError(f"{name} must be >= 0.")
    return as_float


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class WhatsAppBudgetLedger:
    """Thread/process-safe SQLite ledger enforcing monthly WhatsApp cost ceilings.

    Only SHA-256 digests of ``person_id`` are persisted; raw phone numbers are never stored.
    """

    def __init__(
        self,
        db_path: Path | str,
        monthly_ceiling_eur: float = 15.0,
        free_service_quota: int = 1000,
        service_overage_eur: float = 0.03,
        utility_template_eur: float = 0.043,
    ) -> None:
        self.monthly_ceiling_eur = _validate_finite_float(
            monthly_ceiling_eur,
            "monthly_ceiling_eur",
            allow_negative=True,
        )
        if isinstance(free_service_quota, bool) or not isinstance(free_service_quota, int):
            raise TypeError("free_service_quota must be a non-negative integer.")
        if free_service_quota < 0:
            raise ValueError("free_service_quota must be >= 0.")
        self.free_service_quota = free_service_quota
        self.service_overage_eur = _validate_finite_float(
            service_overage_eur,
            "service_overage_eur",
        )
        self.utility_template_eur = _validate_finite_float(
            utility_template_eur,
            "utility_template_eur",
        )

        self._is_memory = str(db_path) == ":memory:"
        self.db_path = Path(":memory:") if self._is_memory else Path(db_path)
        self._memory_conn: sqlite3.Connection | None = None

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

    def _open_raw_connection(self) -> sqlite3.Connection:
        target = ":memory:" if self._is_memory else str(self.db_path)
        conn = sqlite3.connect(target, timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA secure_delete = ON;")
        if not self._is_memory:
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
        """Close the persistent connection when backed by ``:memory:``."""
        if self._memory_conn is not None:
            self._memory_conn.close()
            self._memory_conn = None

    def check_and_record(
        self,
        msg_kind: MsgKind,
        person_id: str,
        month_key: str | None = None,
        meta_msg_id: str | None = None,
    ) -> dict[str, Any]:
        """Atomically enforce the monthly budget ceiling and record one outbound message."""
        if msg_kind not in _VALID_MSG_KINDS:
            raise ValueError(
                f"Invalid msg_kind {msg_kind!r}; expected 'service' or 'utility_template'."
            )
        if not isinstance(person_id, str) or not person_id.strip():
            raise ValueError("person_id must be a non-empty string.")

        resolved_month = _validate_month_key(month_key)
        person_digest = _sha256_hex(person_id.strip())
        created_at = _utc_now_iso()
        clean_meta_id = meta_msg_id.strip() if isinstance(meta_msg_id, str) and meta_msg_id.strip() else None

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                service_row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt
                    FROM whatsapp_usage
                    WHERE month_key = ? AND msg_kind = 'service'
                    """,
                    (resolved_month,),
                ).fetchone()
                spent_row = conn.execute(
                    """
                    SELECT COALESCE(SUM(cost_eur), 0.0) AS spent
                    FROM whatsapp_usage
                    WHERE month_key = ?
                    """,
                    (resolved_month,),
                ).fetchone()

                service_count = int(service_row["cnt"])
                current_spent = float(spent_row["spent"])

                if msg_kind == "service":
                    cost = 0.0 if service_count < self.free_service_quota else self.service_overage_eur
                else:
                    cost = self.utility_template_eur

                exceeded = (
                    self.monthly_ceiling_eur < 0
                    or (cost > 0 and (current_spent + cost) > self.monthly_ceiling_eur + 1e-9)
                    or (cost == 0 and current_spent > self.monthly_ceiling_eur + 1e-9)
                )
                if exceeded:
                    conn.execute("ROLLBACK;")
                    raise BudgetExceededError(
                        f"Monthly WhatsApp budget ceiling ({self.monthly_ceiling_eur:.2f} EUR) reached"
                    )

                cur = conn.execute(
                    """
                    INSERT INTO whatsapp_usage (
                        month_key,
                        msg_kind,
                        cost_eur,
                        person_id_sha256,
                        meta_msg_id,
                        created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        resolved_month,
                        msg_kind,
                        cost,
                        person_digest,
                        clean_meta_id,
                        created_at,
                    ),
                )
                usage_id = int(cur.lastrowid)
                conn.execute("COMMIT;")
            except BudgetExceededError:
                raise
            except Exception:
                conn.execute("ROLLBACK;")
                raise

        new_service_count = service_count + (1 if msg_kind == "service" else 0)
        new_spent = round(current_spent + cost, 4)
        return {
            "usage_id": usage_id,
            "msg_kind": msg_kind,
            "month_key": resolved_month,
            "cost_eur": round(cost, 4),
            "month_spent_eur": new_spent,
            "month_service_count": new_service_count,
            "monthly_ceiling_eur": self.monthly_ceiling_eur,
            "free_service_remaining": max(0, self.free_service_quota - new_service_count),
        }

    def refund_usage(self, usage_id: int) -> bool:
        """Delete a reserved usage row when an outbound Meta API call fails transiently."""
        if isinstance(usage_id, bool) or not isinstance(usage_id, int) or usage_id <= 0:
            raise ValueError("usage_id must be a positive integer.")
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                cur = conn.execute("DELETE FROM whatsapp_usage WHERE id = ?", (usage_id,))
                deleted = cur.rowcount == 1
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        return deleted

    def get_monthly_summary(self, month_key: str | None = None) -> dict[str, Any]:
        """Return aggregated usage and circuit-breaker status for ``month_key`` (UTC YYYY-MM)."""
        resolved_month = _validate_month_key(month_key)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT msg_kind, COUNT(*) AS cnt, COALESCE(SUM(cost_eur), 0.0) AS spent
                FROM whatsapp_usage
                WHERE month_key = ?
                GROUP BY msg_kind
                """,
                (resolved_month,),
            ).fetchall()

        service_count = 0
        utility_count = 0
        spent_eur = 0.0
        for row in rows:
            kind = str(row["msg_kind"])
            cnt = int(row["cnt"])
            spent_eur += float(row["spent"])
            if kind == "service":
                service_count = cnt
            elif kind == "utility_template":
                utility_count = cnt

        spent_rounded = round(spent_eur, 4)
        remaining_eur = round(max(0.0, self.monthly_ceiling_eur - spent_eur), 4)
        utility_circuit_open = (
            self.monthly_ceiling_eur < 0
            or (spent_eur + self.utility_template_eur) > self.monthly_ceiling_eur + 1e-9
        )
        service_circuit_open = (
            self.monthly_ceiling_eur < 0
            or (
                service_count >= self.free_service_quota
                and (spent_eur + self.service_overage_eur) > self.monthly_ceiling_eur + 1e-9
            )
            or spent_eur > self.monthly_ceiling_eur + 1e-9
        )

        return {
            "month_key": resolved_month,
            "service_count": service_count,
            "utility_template_count": utility_count,
            "total_messages": service_count + utility_count,
            "spent_eur": spent_rounded,
            "monthly_ceiling_eur": self.monthly_ceiling_eur,
            "remaining_eur": remaining_eur,
            "free_service_quota": self.free_service_quota,
            "free_service_remaining": max(0, self.free_service_quota - service_count),
            "utility_circuit_open": utility_circuit_open,
            "service_circuit_open": service_circuit_open,
            "circuit_open": utility_circuit_open and service_circuit_open
            if self.monthly_ceiling_eur >= 0
            else True,
        }

    def mark_inbound_processed(self, inbound_msg_id: str) -> bool:
        """Record an inbound Meta message ID idempotently.

        Returns ``True`` if newly inserted, or ``False`` on a duplicate webhook retry.
        """
        if not isinstance(inbound_msg_id, str) or not inbound_msg_id.strip():
            raise ValueError("inbound_msg_id must be a non-empty string.")
        clean_id = inbound_msg_id.strip()
        processed_at = _utc_now_iso()

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO processed_inbound (inbound_msg_id, processed_at)
                    VALUES (?, ?)
                    """,
                    (clean_id, processed_at),
                )
                inserted = cur.rowcount == 1
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        return inserted

    def delete_inbound_processed(self, inbound_msg_id: str) -> bool:
        """Roll back an inbound message ID marker after an unexpected processing error."""
        if not isinstance(inbound_msg_id, str) or not inbound_msg_id.strip():
            return False
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                cur = conn.execute(
                    "DELETE FROM processed_inbound WHERE inbound_msg_id = ?",
                    (inbound_msg_id.strip(),),
                )
                deleted = cur.rowcount == 1
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        return deleted

    def has_reminder_sent(self, reminder_key: str) -> bool:
        """Return ``True`` if a proactive reminder key was already recorded."""
        if not isinstance(reminder_key, str) or not reminder_key.strip():
            raise ValueError("reminder_key must be a non-empty string.")
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM sent_reminders WHERE reminder_key = ?",
                (reminder_key.strip(),),
            ).fetchone()
        return row is not None

    def mark_reminder_sent(self, reminder_key: str) -> bool:
        """Atomically reserve a proactive reminder key. Returns ``False`` if already sent."""
        if not isinstance(reminder_key, str) or not reminder_key.strip():
            raise ValueError("reminder_key must be a non-empty string.")
        clean_key = reminder_key.strip()
        sent_at = _utc_now_iso()

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO sent_reminders (reminder_key, sent_at)
                    VALUES (?, ?)
                    """,
                    (clean_key, sent_at),
                )
                inserted = cur.rowcount == 1
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        return inserted

    def delete_reminder_sent(self, reminder_key: str) -> None:
        """Remove a reserved reminder key (e.g. when blocked by the budget circuit breaker)."""
        if not isinstance(reminder_key, str) or not reminder_key.strip():
            return
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    "DELETE FROM sent_reminders WHERE reminder_key = ?",
                    (reminder_key.strip(),),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
