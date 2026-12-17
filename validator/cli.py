"""Command-line entrypoint for ``brain-validate``."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from validator.rules import ValidationReport, validate_directories


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="brain-validate",
        description=(
            "Validate Company Brain Markdown entities against JSON Schemas, "
            "field security levels, cross-level link rules, and RGPD checks."
        ),
    )
    parser.add_argument("--n1", type=Path, help="Path to level-1 (Membres) repository directory.")
    parser.add_argument("--n2", type=Path, help="Path to level-2 (Leaders) repository directory.")
    parser.add_argument("--n3", type=Path, help="Path to level-3 (Exécutif) repository directory.")
    parser.add_argument(
        "--dir",
        type=Path,
        help="Path to a single repository directory (must be paired with --level).",
    )
    parser.add_argument(
        "--level",
        type=int,
        choices=(1, 2, 3),
        help="Security level (1, 2, or 3) for --dir.",
    )
    parser.add_argument(
        "--allow-email-domain",
        action="append",
        default=[],
        metavar="DOMAIN",
        help=(
            "Allowlist an institutional email domain (repeatable). "
            "By default, all email addresses are rejected."
        ),
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit validation report as JSON on stdout.",
    )
    return parser


def _resolve_level_dirs(args: argparse.Namespace) -> dict[int, Path]:
    if (args.dir is None) != (args.level is None):
        raise ValueError("--dir and --level must be specified together.")

    level_dirs: dict[int, Path] = {}
    for level, flag_path in ((1, args.n1), (2, args.n2), (3, args.n3)):
        if flag_path is not None:
            level_dirs[level] = flag_path

    if args.dir is not None and args.level is not None:
        if args.level in level_dirs:
            raise ValueError(
                f"Conflicting directory options for level {args.level} (--n{args.level} and --dir)."
            )
        level_dirs[args.level] = args.dir

    if not level_dirs:
        raise ValueError(
            "Specify at least one directory via --n1/--n2/--n3 or --dir <path> --level <1|2|3>."
        )

    return level_dirs


def _emit_error_text_or_json(message: str, *, json_output: bool) -> None:
    if json_output:
        payload = {
            "valid": False,
            "checked_files": 0,
            "levels": {},
            "errors": [
                {
                    "path": "",
                    "level": None,
                    "rule": "cli",
                    "field": None,
                    "message": message,
                }
            ],
            "error_count": 1,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"ERROR: {message}", file=sys.stderr)


def _format_report_text(report: ValidationReport) -> str:
    level_list = ", ".join(str(lvl) for lvl in sorted(report.levels))
    if report.valid:
        return (
            f"OK: {report.checked_files} file(s) validated across level(s) {level_list} "
            "with 0 errors."
        )

    lines = [
        (
            f"FAILED: {len(report.issues)} error(s) across {report.checked_files} file(s) "
            f"(level(s) {level_list}):"
        )
    ]
    for issue in report.issues:
        field_part = f" [{issue.field}]" if issue.field else ""
        lines.append(f"  - {issue.path} ({issue.rule}{field_part}): {issue.message}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint returning 0 if all documents pass validation, else 1."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        level_dirs = _resolve_level_dirs(args)
        report = validate_directories(
            level_dirs,
            allowed_email_domains=args.allow_email_domain,
        )
    except (OSError, ValueError) as exc:
        _emit_error_text_or_json(str(exc), json_output=args.json_output)
        return 1

    if args.json_output:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        stream = sys.stdout if report.valid else sys.stderr
        print(_format_report_text(report), file=stream)

    return 0 if report.valid else 1


if __name__ == "__main__":
    raise SystemExit(main())
