"""CLI entrypoint for ``brain-whatsapp`` (webhook server, reminders, and budget status)."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from collections.abc import Sequence
from pathlib import Path

import uvicorn

from contacts.store import ContactsVault
from whatsapp.budget import WhatsAppBudgetLedger
from whatsapp.client import WhatsAppClientConfig, WhatsAppClientError, WhatsAppCloudClient
from whatsapp.reminders import send_due_task_reminders
from whatsapp.webhook import WhatsAppServiceConfig, create_app


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="brain-whatsapp",
        description="Official Meta WhatsApp Cloud API connector for Company Brain for Asso.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    serve = subparsers.add_parser("serve", help="Run the WhatsApp webhook ASGI server.")
    serve.add_argument(
        "--host",
        default=os.environ.get("WHATSAPP_HOST", "0.0.0.0"),
        help="Bind host (default: 0.0.0.0).",
    )
    serve.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("WHATSAPP_PORT", "8002")),
        help="Bind port (default: 8002).",
    )
    serve.add_argument(
        "--log-level",
        default=os.environ.get("LOG_LEVEL", "info"),
        help="Uvicorn log level (default: info).",
    )

    reminders = subparsers.add_parser(
        "send-reminders",
        help="Send due-task WhatsApp utility template reminders with level anti-leak checks.",
    )
    reminders.add_argument(
        "--horizon-days",
        type=int,
        default=7,
        help="Include tasks due up to N days from reference date (default: 7).",
    )
    reminders.add_argument(
        "--date",
        dest="reference_date",
        default=None,
        help="Optional ISO reference date YYYY-MM-DD (default: today UTC).",
    )
    reminders.add_argument(
        "--db-dir",
        type=Path,
        default=None,
        help="Directory containing n1.db, n2.db, n3.db (default: $BRAIN_DB_DIR).",
    )
    reminders.add_argument(
        "--contacts-db",
        type=Path,
        default=None,
        help="Path to encrypted contacts.db (default: $BRAIN_CONTACTS_DB).",
    )
    reminders.add_argument(
        "--ledger-db",
        type=Path,
        default=None,
        help="Path to WhatsApp budget ledger SQLite DB (default: $WHATSAPP_LEDGER_DB).",
    )
    reminders.add_argument(
        "--template-name",
        default="asso_task_reminder",
        help="Approved Meta utility template name (default: asso_task_reminder).",
    )
    reminders.add_argument(
        "--language",
        default="fr",
        help="Template language code (default: fr).",
    )
    reminders.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit JSON output on stdout.",
    )

    budget = subparsers.add_parser(
        "budget-status",
        help="Inspect monthly WhatsApp usage and budget circuit-breaker status.",
    )
    budget.add_argument(
        "--month",
        dest="month_key",
        default=None,
        help="Optional month key YYYY-MM (default: current UTC month).",
    )
    budget.add_argument(
        "--ledger-db",
        type=Path,
        default=None,
        help="Path to WhatsApp budget ledger SQLite DB (default: $WHATSAPP_LEDGER_DB).",
    )
    budget.add_argument(
        "--monthly-budget",
        type=float,
        default=None,
        help="Override monthly EUR ceiling (default: $WHATSAPP_MONTHLY_BUDGET_EUR or 15.0).",
    )
    budget.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit JSON output on stdout.",
    )

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint returning 0 on success and 1 on failure."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        config = WhatsAppServiceConfig.from_env()

        if args.command == "serve":
            app = create_app(config)
            uvicorn.run(
                app,
                host=args.host,
                port=args.port,
                log_level=str(args.log_level).strip().lower(),
            )
            return 0

        if args.command == "send-reminders":
            db_dir = args.db_dir or config.db_dir
            contacts_db = args.contacts_db or config.contacts_db_path
            ledger_db = args.ledger_db or config.ledger_db_path
            vault = ContactsVault(
                db_path=contacts_db,
                master_key=config.contacts_master_key,
                read_only=True,
            )
            ledger = WhatsAppBudgetLedger(
                db_path=ledger_db,
                monthly_ceiling_eur=config.monthly_budget_eur,
                free_service_quota=config.free_service_quota,
                service_overage_eur=config.service_overage_eur,
                utility_template_eur=config.utility_template_eur,
            )
            client_cfg = config.client_config or WhatsAppClientConfig.from_env()
            client = WhatsAppCloudClient(client_cfg)
            summary = send_due_task_reminders(
                db_dir=db_dir,
                vault=vault,
                ledger=ledger,
                client=client,
                horizon_days=args.horizon_days,
                reference_date=args.reference_date,
                template_name=args.template_name,
                language_code=args.language,
            )
            if args.json_output:
                print(json.dumps(summary, ensure_ascii=False, indent=2))
            else:
                print(
                    f"Reminders ({summary['reference_date']} -> {summary['cutoff_date']}): "
                    f"sent={summary['sent']} "
                    f"skipped_already_sent={summary['skipped_already_sent']} "
                    f"skipped_insufficient_level={summary['skipped_insufficient_level']} "
                    f"skipped_opted_out={summary['skipped_opted_out']} "
                    f"circuit_breaker_tripped={summary['circuit_breaker_tripped']}"
                )
            return 0

        if args.command == "budget-status":
            ledger_db = args.ledger_db or config.ledger_db_path
            ceiling = (
                args.monthly_budget
                if args.monthly_budget is not None
                else config.monthly_budget_eur
            )
            ledger = WhatsAppBudgetLedger(
                db_path=ledger_db,
                monthly_ceiling_eur=ceiling,
                free_service_quota=config.free_service_quota,
                service_overage_eur=config.service_overage_eur,
                utility_template_eur=config.utility_template_eur,
            )
            summary = ledger.get_monthly_summary(month_key=args.month_key)
            if args.json_output:
                print(json.dumps(summary, ensure_ascii=False, indent=2))
            else:
                print(
                    f"WhatsApp Budget ({summary['month_key']}): "
                    f"spent={summary['spent_eur']:.4f} EUR / "
                    f"{summary['monthly_ceiling_eur']:.2f} EUR | "
                    f"service={summary['service_count']} "
                    f"(free_remaining={summary['free_service_remaining']}) | "
                    f"utility_templates={summary['utility_template_count']} | "
                    f"circuit_open={summary['circuit_open']}"
                )
            return 0

        parser.print_help(sys.stderr)
        return 1
    except (OSError, RuntimeError, TypeError, ValueError, WhatsAppClientError, sqlite3.Error) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
