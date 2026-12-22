"""CLI entrypoint `brain-digest` for previewing and sending level-isolated weekly digests."""

from __future__ import annotations

import argparse
import importlib
import inspect
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from digest.generator import generate_weekly_digest, send_weekly_digest
from digest.mailer import Mailer, MailerError, SMTPConfig


def _parse_to_addresses(raw_values: Sequence[str]) -> list[str]:
    addresses: list[str] = []
    for raw in raw_values:
        for part in raw.split(","):
            cleaned = part.strip()
            if cleaned:
                addresses.append(cleaned)
    return addresses


def _load_contacts_recipients(contacts_db: Path, target_level: int) -> list[str]:
    """Dynamically import `contacts.store.ContactsVault` at runtime and query digest opt-ins."""
    store_mod = importlib.import_module("contacts.store")
    vault_cls = store_mod.ContactsVault

    sig = inspect.signature(vault_cls.__init__)
    params = sig.parameters
    master_key = os.environ.get("BRAIN_CONTACTS_MASTER_KEY")

    kwargs: dict[str, Any] = {}
    if "db_path" in params:
        kwargs["db_path"] = contacts_db
    if "master_key" in params and master_key:
        kwargs["master_key"] = master_key
    if "read_only" in params:
        kwargs["read_only"] = True

    vault = vault_cls(**kwargs) if kwargs else vault_cls(contacts_db)
    try:
        raw_recipients = vault.list_digest_recipients(target_level=target_level)
    finally:
        close_fn = getattr(vault, "close", None)
        if callable(close_fn):
            close_fn()

    emails: list[str] = []
    for item in raw_recipients:
        if isinstance(item, str):
            emails.append(item.strip())
        elif isinstance(item, dict) and isinstance(item.get("email"), str):
            emails.append(item["email"].strip())
        elif hasattr(item, "email") and isinstance(item.email, str):
            emails.append(item.email.strip())
    return [e for e in emails if e]


def _dedupe_emails(emails: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for addr in emails:
        cleaned = addr.strip()
        if not cleaned:
            continue
        key = cleaned.lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(cleaned)
    return result


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="brain-digest",
        description="Preview or send level-isolated weekly Company Brain digests.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    preview_p = subparsers.add_parser("preview", help="Render a level-isolated digest to stdout.")
    preview_p.add_argument("--level", type=int, choices=(1, 2, 3), required=True)
    preview_p.add_argument("--db-dir", type=Path, required=True)
    preview_p.add_argument("--since", dest="since_date", default=None)
    preview_p.add_argument("--json", action="store_true", dest="as_json")

    send_p = subparsers.add_parser("send", help="Send a level-isolated weekly digest via SMTP.")
    send_p.add_argument("--level", type=int, choices=(2, 3), required=True)
    send_p.add_argument("--db-dir", type=Path, required=True)
    send_p.add_argument("--contacts-db", type=Path, default=None)
    send_p.add_argument("--to", action="append", default=[])
    send_p.add_argument("--since", dest="since_date", default=None)
    send_p.add_argument("--json", action="store_true", dest="as_json")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint registered as `brain-digest`."""
    args = _build_parser().parse_args(argv)
    try:
        if args.command == "preview":
            digest = generate_weekly_digest(args.db_dir, args.level, since_date=args.since_date)
            if args.as_json:
                print(json.dumps(digest, ensure_ascii=False, indent=2))
            else:
                print(digest["markdown_body"], end="")
            return 0

        if args.command == "send":
            recipients: list[str] = _parse_to_addresses(args.to)
            if args.contacts_db is not None:
                recipients.extend(_load_contacts_recipients(args.contacts_db, args.level))
            recipients = _dedupe_emails(recipients)
            if not recipients:
                print(
                    "error: no recipients provided; pass --to and/or --contacts-db.",
                    file=sys.stderr,
                )
                return 2

            mailer = Mailer(SMTPConfig.from_env())
            result = send_weekly_digest(
                args.db_dir,
                args.level,
                recipients,
                mailer,
                since_date=args.since_date,
            )
            if args.as_json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                delivery = result["delivery"]
                print(
                    f"Digest level {args.level} {delivery['status']} "
                    f"to {delivery['recipient_count']} recipient(s)."
                )
            return 0
    except (ValueError, FileNotFoundError, MailerError, RuntimeError, ImportError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
