"""Command-line entrypoint for ``brain-contacts``."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidTag

from contacts.store import ContactRecord, ContactsVault

ENV_DB = "BRAIN_CONTACTS_DB"
ENV_MASTER_KEY = "BRAIN_CONTACTS_MASTER_KEY"
DEFAULT_DB = "./contacts.db"


def _add_common_options(parser: argparse.ArgumentParser, *, suppress_defaults: bool) -> None:
    if suppress_defaults:
        parser.add_argument(
            "--db",
            default=argparse.SUPPRESS,
            help=f"Path to contacts SQLite database (env {ENV_DB}, default {DEFAULT_DB}).",
        )
        parser.add_argument(
            "--json",
            action="store_true",
            dest="json_output",
            default=argparse.SUPPRESS,
            help="Emit JSON output on stdout.",
        )
    else:
        parser.add_argument(
            "--db",
            default=None,
            help=f"Path to contacts SQLite database (env {ENV_DB}, default {DEFAULT_DB}).",
        )
        parser.add_argument(
            "--json",
            action="store_true",
            dest="json_output",
            default=False,
            help="Emit JSON output on stdout.",
        )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="brain-contacts",
        description="Manage the encrypted RGPD contacts vault for Company Brain for Asso.",
    )
    _add_common_options(parser, suppress_defaults=False)

    subparsers = parser.add_subparsers(dest="command", required=True)

    upsert_parser = subparsers.add_parser(
        "upsert",
        help="Insert or replace an encrypted contact record.",
    )
    _add_common_options(upsert_parser, suppress_defaults=True)
    upsert_parser.add_argument(
        "--id",
        dest="person_id",
        required=True,
        help="Entity identifier (personne/<slug>).",
    )
    upsert_parser.add_argument(
        "--level",
        type=int,
        choices=(1, 2, 3),
        required=True,
        help="Access level (1=Membres, 2=Leaders, 3=Exécutif).",
    )
    upsert_parser.add_argument("--email", default=None, help="Member email address.")
    upsert_parser.add_argument(
        "--whatsapp",
        default=None,
        help="Member WhatsApp phone number (normalized to E.164).",
    )
    upsert_parser.add_argument("--name", default=None, help="Member full name.")
    upsert_parser.add_argument(
        "--digest-opt-in",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Receive weekly level-filtered email digest (default: enabled).",
    )
    upsert_parser.add_argument(
        "--whatsapp-opt-in",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Opt in to 1-to-1 WhatsApp channel (default: disabled).",
    )
    upsert_parser.add_argument(
        "--consent-source",
        default="adhesion",
        help="Source of consent metadata (default: adhesion).",
    )
    upsert_parser.add_argument(
        "--consent-at",
        default="",
        help="UTC ISO-8601 consent timestamp (default: now).",
    )

    get_parser = subparsers.add_parser(
        "get",
        help="Look up a contact by --id, --email, or --whatsapp.",
    )
    _add_common_options(get_parser, suppress_defaults=True)
    lookup_group = get_parser.add_mutually_exclusive_group(required=True)
    lookup_group.add_argument("--id", dest="person_id", help="Lookup by personne/<slug>.")
    lookup_group.add_argument("--email", help="Lookup by email blind index.")
    lookup_group.add_argument("--whatsapp", help="Lookup by WhatsApp E.164 blind index.")

    list_parser = subparsers.add_parser(
        "list",
        help="List all contacts stored in the vault.",
    )
    _add_common_options(list_parser, suppress_defaults=True)

    erase_parser = subparsers.add_parser(
        "erase",
        help="RGPD erase a contact, purge magic links, log receipt hash, and VACUUM.",
    )
    _add_common_options(erase_parser, suppress_defaults=True)
    erase_parser.add_argument(
        "--id",
        dest="person_id",
        required=True,
        help="Entity identifier (personne/<slug>) to erase.",
    )
    erase_parser.add_argument(
        "--reason",
        default="rgpd_request",
        help="Generic erasure reason code without PII (default: rgpd_request).",
    )

    return parser


def _resolve_db_path(args: argparse.Namespace) -> Path:
    raw = args.db or os.environ.get(ENV_DB) or DEFAULT_DB
    return Path(raw)


def _format_contact_line(record: ContactRecord) -> str:
    return (
        f"{record.person_id} | level={record.level} | "
        f"name={record.full_name or '-'} | "
        f"email={record.email or '-'} | "
        f"whatsapp={record.whatsapp_phone or '-'} | "
        f"digest={int(record.digest_opt_in)} | "
        f"whatsapp_opt_in={int(record.whatsapp_opt_in)}"
    )


def _emit(payload: Any, *, text: str, json_output: bool) -> None:
    if json_output:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(text)


def _emit_error(message: str, *, json_output: bool) -> None:
    if json_output:
        print(json.dumps({"error": message}, ensure_ascii=False, indent=2), file=sys.stderr)
    else:
        print(f"ERROR: {message}", file=sys.stderr)


def _open_vault(args: argparse.Namespace) -> ContactsVault:
    master_key = os.environ.get(ENV_MASTER_KEY, "")
    db_path = _resolve_db_path(args)
    return ContactsVault(db_path=db_path, master_key=master_key)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint returning 0 on success and 1 on failure."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    json_output = bool(args.json_output)

    try:
        vault = _open_vault(args)

        if args.command == "upsert":
            record = ContactRecord(
                person_id=args.person_id,
                level=args.level,
                email=args.email,
                whatsapp_phone=args.whatsapp,
                full_name=args.name,
                digest_opt_in=bool(args.digest_opt_in),
                whatsapp_opt_in=bool(args.whatsapp_opt_in),
                consent_at=args.consent_at,
                consent_source=args.consent_source,
            )
            saved = vault.upsert(record)
            _emit(
                asdict(saved),
                text=f"UPSERTED: {_format_contact_line(saved)}",
                json_output=json_output,
            )
            return 0

        if args.command == "get":
            if args.person_id is not None:
                found = vault.get_by_person_id(args.person_id)
            elif args.email is not None:
                found = vault.get_by_email(args.email)
            else:
                found = vault.get_by_whatsapp(args.whatsapp)

            if found is None:
                _emit_error("Contact not found.", json_output=json_output)
                return 1
            _emit(asdict(found), text=_format_contact_line(found), json_output=json_output)
            return 0

        if args.command == "list":
            contacts = vault.list_all()
            if not contacts:
                _emit([], text="(no contacts)", json_output=json_output)
            else:
                _emit(
                    [asdict(item) for item in contacts],
                    text="\n".join(_format_contact_line(item) for item in contacts),
                    json_output=json_output,
                )
            return 0

        if args.command == "erase":
            receipt = vault.erase(args.person_id, reason=args.reason)
            status = "ERASED" if receipt["erased"] else "NOT_FOUND_RECEIPT_LOGGED"
            _emit(
                receipt,
                text=(
                    f"{status}: receipt_sha256={receipt['receipt_sha256']} "
                    f"erased_at={receipt['erased_at']}"
                ),
                json_output=json_output,
            )
            return 0

        _emit_error(f"Unknown command: {args.command}", json_output=json_output)
        return 1
    except (InvalidTag, OSError, sqlite3.Error, ValueError) as exc:
        _emit_error(str(exc), json_output=json_output)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
