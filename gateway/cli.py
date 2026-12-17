"""CLI entry point for brain-gateway (HTTP/Streamable HTTP and stdio transports)."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from pathlib import Path

import anyio
import uvicorn

from gateway.auth import principal_context, resolve_stdio_principal
from gateway.server import (
    GatewayConfig,
    create_http_app,
    create_mcp_server,
    get_gateway_version,
)

VALID_LOG_LEVELS: frozenset[str] = frozenset(
    {"critical", "error", "warning", "info", "debug", "trace"}
)


def resolve_log_level(raw: str | None = None) -> str:
    """Resolve uvicorn log level from argument or LOG_LEVEL env var."""
    candidate = (raw if raw is not None else os.environ.get("LOG_LEVEL", "info")).strip().lower()
    if candidate not in VALID_LOG_LEVELS:
        raise ValueError(
            f"Invalid LOG_LEVEL {candidate!r}; expected one of: {', '.join(sorted(VALID_LOG_LEVELS))}."
        )
    return candidate


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="brain-gateway",
        description="Read-only multi-level MCP Gateway for company-brain-for-asso.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {get_gateway_version()}",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    serve = subparsers.add_parser("serve", help="Run the MCP gateway server.")
    serve.add_argument(
        "--transport",
        choices=("http", "stdio"),
        default=os.environ.get("BRAIN_TRANSPORT", "http"),
        help="Transport protocol (http or stdio).",
    )
    serve.add_argument(
        "--host",
        default=os.environ.get("BRAIN_HOST", "0.0.0.0"),
        help="Bind host for HTTP transport (default: 0.0.0.0).",
    )
    serve.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("BRAIN_PORT", "8000")),
        help="Bind port for HTTP transport (default: 8000).",
    )
    serve.add_argument(
        "--db-dir",
        type=Path,
        default=Path(os.environ.get("BRAIN_DB_DIR", "db")),
        help="Directory containing n1.db, n2.db, n3.db (default: $BRAIN_DB_DIR or ./db).",
    )
    serve.add_argument(
        "--audit-log",
        type=Path,
        default=None,
        help="Optional path for JSONL audit log (default: $BRAIN_AUDIT_LOG or <db-dir>/audit.jsonl).",
    )
    serve.add_argument(
        "--level",
        type=int,
        choices=(1, 2, 3),
        default=None,
        help="Explicit access level (1, 2, or 3) for stdio transport.",
    )
    serve.add_argument(
        "--user",
        default=None,
        help="User identifier for stdio audit logs (default: $BRAIN_STDIO_USER or local-dev).",
    )
    serve.add_argument(
        "--log-level",
        default=None,
        help="Uvicorn log level (default: $LOG_LEVEL or info).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command != "serve":
        parser.print_help(sys.stderr)
        return 2

    if args.transport == "stdio":
        try:
            principal = resolve_stdio_principal(user=args.user, level=args.level)
        except (PermissionError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2

        mcp = create_mcp_server(
            db_dir=args.db_dir,
            audit_log=args.audit_log,
            default_principal=principal,
        )
        with principal_context(principal):
            anyio.run(mcp.run_stdio_async)
        return 0

    config = GatewayConfig.from_env(db_dir=args.db_dir, audit_log=args.audit_log)
    log_level = resolve_log_level(args.log_level)
    app = create_http_app(config)
    uvicorn.run(app, host=args.host, port=args.port, log_level=log_level)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
