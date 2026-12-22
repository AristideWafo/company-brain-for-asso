"""Proactive task reminders via approved Meta WhatsApp ``utility`` templates."""

from __future__ import annotations

import os
import sqlite3
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from contacts.store import ContactsVault
from whatsapp.budget import BudgetExceededError, WhatsAppBudgetLedger
from whatsapp.client import WhatsAppClientError, WhatsAppCloudClient

CLOSED_TASK_STATUSES: frozenset[str] = frozenset(
    {"done", "closed", "termine", "terminé", "completed"}
)
CONFIDENTIAL_N3_TASK_TITLE = "Tâche confidentielle Bureau (voir MCP N3)"
CONFIDENTIAL_N3_PROJECT_LABEL = "projet-bureau-n3"
_VALID_LEVELS: tuple[int, ...] = (1, 2, 3)


def _readonly_sqlite_uri(path: Path) -> str:
    return f"{path.resolve().as_uri()}?mode=ro"


def _parse_reference_date(reference_date: str | None) -> date:
    if reference_date is None:
        return datetime.now(UTC).date()
    return date.fromisoformat(reference_date.strip())


def _parse_due_date(raw: Any) -> date | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if len(cleaned) < 10:
        return None
    try:
        return date.fromisoformat(cleaned[:10])
    except ValueError:
        return None


def _extract_message_id(response: dict[str, Any]) -> str | None:
    messages = response.get("messages")
    if isinstance(messages, list) and messages and isinstance(messages[0], dict):
        msg_id = messages[0].get("id")
        if isinstance(msg_id, str) and msg_id.strip():
            return msg_id.strip()
    return None


def _load_candidate_tasks(db_dir: Path) -> list[dict[str, Any]]:
    """Read tasks across ``n1.db``, ``n2.db``, and ``n3.db`` keeping highest level on collision."""
    tasks_by_id: dict[str, dict[str, Any]] = {}
    for db_level in _VALID_LEVELS:
        db_path = db_dir / f"n{db_level}.db"
        if not os.path.lexists(db_path):
            continue
        conn = sqlite3.connect(_readonly_sqlite_uri(db_path), uri=True)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON;")
            rows = conn.execute(
                """
                SELECT task_id, projet_id, title, status, assignee, due_date, url, niveau
                FROM tasks
                """
            ).fetchall()
        finally:
            conn.close()

        for row in rows:
            task_id = str(row["task_id"])
            row_level_raw = row["niveau"]
            row_level = int(row_level_raw) if isinstance(row_level_raw, int) else db_level
            effective_level = max(db_level, min(3, max(1, row_level)))
            candidate: dict[str, Any] = {
                "task_id": task_id,
                "projet_id": str(row["projet_id"] or ""),
                "title": str(row["title"] or ""),
                "status": str(row["status"] or ""),
                "assignee": str(row["assignee"]).strip() if row["assignee"] else "",
                "due_date": str(row["due_date"]).strip() if row["due_date"] else "",
                "url": str(row["url"]) if row["url"] else None,
                "niveau": effective_level,
            }
            existing = tasks_by_id.get(task_id)
            if existing is None or effective_level >= existing["niveau"]:
                tasks_by_id[task_id] = candidate

    return sorted(
        tasks_by_id.values(),
        key=lambda item: (item["due_date"] or "9999-12-31", item["task_id"]),
    )


def send_due_task_reminders(
    db_dir: Path,
    vault: ContactsVault,
    ledger: WhatsAppBudgetLedger,
    client: WhatsAppCloudClient,
    horizon_days: int = 7,
    reference_date: str | None = None,
    template_name: str = "asso_task_reminder",
    language_code: str = "fr",
) -> dict[str, Any]:
    """Send due-task WhatsApp utility template reminders with strict level anti-leak checks.

    - Only contacts with ``whatsapp_opt_in=True``, a valid phone number, and
      ``contact.level >= task["niveau"]`` receive a reminder.
    - Tasks at level 3 have their title redacted before traversing Meta's servers.
    - Reminders are deduplicated via ``sent_reminders`` using ``f"{task_id}:{due_date}"``.
    - Stops cleanly with ``circuit_breaker_tripped=True`` if the monthly EUR ceiling is hit.
    """
    if isinstance(horizon_days, bool) or not isinstance(horizon_days, int) or horizon_days < 0:
        raise ValueError("horizon_days must be a non-negative integer.")

    resolved_db_dir = Path(db_dir)
    ref_date = _parse_reference_date(reference_date)
    cutoff_date = ref_date + timedelta(days=horizon_days)

    tasks = _load_candidate_tasks(resolved_db_dir)
    due_tasks: list[tuple[dict[str, Any], date]] = []
    for task in tasks:
        if task["status"].strip().lower() in CLOSED_TASK_STATUSES:
            continue
        if not task["assignee"]:
            continue
        due_dt = _parse_due_date(task["due_date"])
        if due_dt is None or due_dt > cutoff_date:
            continue
        due_tasks.append((task, due_dt))

    sent = 0
    skipped_already_sent = 0
    skipped_insufficient_level = 0
    skipped_no_contact = 0
    skipped_opted_out = 0
    circuit_breaker_tripped = False
    errors: list[dict[str, Any]] = []
    results: list[dict[str, Any]] = []

    for task, due_dt in due_tasks:
        task_id = task["task_id"]
        due_date_str = due_dt.isoformat()
        task_level = int(task["niveau"])
        reminder_key = f"{task_id}:{due_date_str}"

        if ledger.has_reminder_sent(reminder_key):
            skipped_already_sent += 1
            continue

        try:
            contact = vault.get_by_person_id(task["assignee"])
        except ValueError:
            skipped_no_contact += 1
            continue

        if contact is None:
            skipped_no_contact += 1
            continue

        if not contact.whatsapp_opt_in or not contact.whatsapp_phone:
            skipped_opted_out += 1
            continue

        # Anti-leak gate: NEVER send a reminder if the member's level is lower than the task level.
        if contact.level < task_level:
            skipped_insufficient_level += 1
            results.append(
                {
                    "task_id": task_id,
                    "due_date": due_date_str,
                    "niveau": task_level,
                    "status": "skipped_insufficient_level",
                }
            )
            continue

        # Reserve idempotency slot before budget check & outbound send.
        if not ledger.mark_reminder_sent(reminder_key):
            skipped_already_sent += 1
            continue

        try:
            usage = ledger.check_and_record("utility_template", contact.person_id)
        except BudgetExceededError:
            ledger.delete_reminder_sent(reminder_key)
            circuit_breaker_tripped = True
            results.append(
                {
                    "task_id": task_id,
                    "due_date": due_date_str,
                    "niveau": task_level,
                    "status": "budget_circuit_open",
                }
            )
            break

        usage_id = int(usage["usage_id"])
        redacted = task_level == 3
        display_title = CONFIDENTIAL_N3_TASK_TITLE if redacted else task["title"]
        display_project = CONFIDENTIAL_N3_PROJECT_LABEL if redacted else task["projet_id"]
        body_parameters = [
            contact.full_name or contact.person_id,
            display_title,
            display_project,
            due_date_str,
        ]

        try:
            response = client.send_utility_template(
                to_e164=contact.whatsapp_phone,
                template_name=template_name,
                language_code=language_code,
                body_parameters=body_parameters,
            )
        except WhatsAppClientError as exc:
            ledger.refund_usage(usage_id)
            ledger.delete_reminder_sent(reminder_key)
            errors.append({"task_id": task_id, "error": str(exc)})
            results.append(
                {
                    "task_id": task_id,
                    "due_date": due_date_str,
                    "niveau": task_level,
                    "status": "error",
                }
            )
            continue

        sent += 1
        results.append(
            {
                "task_id": task_id,
                "projet_id": display_project,
                "due_date": due_date_str,
                "niveau": task_level,
                "redacted": redacted,
                "message_id": _extract_message_id(response),
                "status": "sent",
            }
        )

    return {
        "reference_date": ref_date.isoformat(),
        "cutoff_date": cutoff_date.isoformat(),
        "horizon_days": horizon_days,
        "scanned_tasks": len(tasks),
        "due_tasks": len(due_tasks),
        "sent": sent,
        "skipped_already_sent": skipped_already_sent,
        "skipped_insufficient_level": skipped_insufficient_level,
        "skipped_no_contact": skipped_no_contact,
        "skipped_opted_out": skipped_opted_out,
        "circuit_breaker_tripped": circuit_breaker_tripped,
        "errors": errors,
        "results": results,
    }
