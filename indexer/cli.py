"""CLI entrypoint (`brain-indexer`) for rebuilding SQLite indexes and running the webhook server."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from collections.abc import Sequence
from pathlib import Path

import httpx
import uvicorn

from indexer.builder import BuildResult, rebuild_all, rebuild_level
from indexer.github_projects import GitHubProjectsConfig, TaskRecord, fetch_project_tasks
from indexer.webhook import WebhookConfig, create_app

logger = logging.getLogger(__name__)


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser for `brain-indexer`."""
    parser = argparse.ArgumentParser(
        prog="brain-indexer",
        description="SQLite FTS5 per-level indexer and GitHub webhook service.",
    )
    parser.add_argument(
        "--log-level",
        type=str.upper,
        default=os.environ.get("LOG_LEVEL", "INFO").upper(),
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Logging verbosity (default: INFO).",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    # Subcommand: rebuild
    rebuild_parser = subparsers.add_parser(
        "rebuild",
        help="Rebuild one or all per-level SQLite FTS5 databases.",
    )
    mode_group = rebuild_parser.add_mutually_exclusive_group(required=True)
    mode_group.add_argument(
        "--all",
        action="store_true",
        help="Rebuild all configured levels (1, 2, 3).",
    )
    mode_group.add_argument(
        "--level",
        type=int,
        choices=[1, 2, 3],
        help="Rebuild a single security level (1, 2, or 3).",
    )
    rebuild_parser.add_argument(
        "--n1",
        default=os.environ.get("BRAIN_REPO_N1"),
        help="Level 1 Markdown repo directory (default: $BRAIN_REPO_N1).",
    )
    rebuild_parser.add_argument(
        "--n2",
        default=os.environ.get("BRAIN_REPO_N2"),
        help="Level 2 Markdown repo directory (default: $BRAIN_REPO_N2).",
    )
    rebuild_parser.add_argument(
        "--n3",
        default=os.environ.get("BRAIN_REPO_N3"),
        help="Level 3 Markdown repo directory (default: $BRAIN_REPO_N3).",
    )
    rebuild_parser.add_argument(
        "--repo-dir",
        default=None,
        help="Markdown repo directory for --level (defaults to $BRAIN_REPO_N<level>).",
    )
    rebuild_parser.add_argument(
        "--db-dir",
        default=os.environ.get("BRAIN_DB_DIR", "./data/db"),
        help="Output directory for n1.db, n2.db, n3.db (default: $BRAIN_DB_DIR or ./data/db).",
    )
    rebuild_parser.add_argument(
        "--no-strict",
        action="store_true",
        help="Skip documents with mismatched `niveau` instead of failing.",
    )
    rebuild_parser.add_argument(
        "--skip-github-projects",
        action="store_true",
        help="Skip GitHub Projects task sync even if GITHUB_* env vars are set.",
    )

    # Subcommand: serve
    serve_parser = subparsers.add_parser(
        "serve",
        help="Start the Starlette/Uvicorn GitHub webhook HTTP server.",
    )
    serve_parser.add_argument(
        "--host",
        default=os.environ.get("INDEXER_HOST", "0.0.0.0"),
        help="Bind host (default: 0.0.0.0).",
    )
    serve_parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("INDEXER_PORT", "8001")),
        help="Bind port (default: 8001).",
    )
    serve_parser.add_argument(
        "--db-dir",
        default=None,
        help="Override $BRAIN_DB_DIR for webhook rebuilds.",
    )
    serve_parser.add_argument("--n1", default=None, help="Override $BRAIN_REPO_N1.")
    serve_parser.add_argument("--n2", default=None, help="Override $BRAIN_REPO_N2.")
    serve_parser.add_argument("--n3", default=None, help="Override $BRAIN_REPO_N3.")

    return parser


def _result_to_dict(result: BuildResult) -> dict[str, object]:
    return {
        "level": result.level,
        "db_path": str(result.db_path),
        "entity_count": result.entity_count,
        "edge_count": result.edge_count,
        "task_count": result.task_count,
        "built_at": result.built_at,
        "skipped_files": list(result.skipped_files),
    }


def _load_optional_github_tasks(skip: bool) -> list[TaskRecord]:
    if skip or GitHubProjectsConfig.from_env() is None:
        return []
    try:
        return fetch_project_tasks()
    except (httpx.HTTPError, RuntimeError, ValueError) as exc:
        logger.warning("GitHub Projects sync failed; continuing without remote tasks: %s", exc)
        return []


def _run_rebuild(args: argparse.Namespace) -> int:
    strict = not args.no_strict
    db_dir = Path(args.db_dir)
    tasks = _load_optional_github_tasks(args.skip_github_projects)

    if args.all:
        repo_dirs: dict[int, Path] = {}
        for level, raw_dir in ((1, args.n1), (2, args.n2), (3, args.n3)):
            if raw_dir and str(raw_dir).strip():
                repo_dirs[level] = Path(str(raw_dir).strip())
        if not repo_dirs:
            print(
                "Error: no repository directories configured; pass --n1/--n2/--n3 or set BRAIN_REPO_N1/2/3.",
                file=sys.stderr,
            )
            return 2

        results = rebuild_all(repo_dirs, db_dir, strict=strict, tasks=tasks)
        summary = {
            "status": "ok",
            "results": [_result_to_dict(results[lvl]) for lvl in sorted(results)],
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    level: int = args.level
    repo_raw = args.repo_dir
    if not repo_raw:
        repo_raw = {1: args.n1, 2: args.n2, 3: args.n3}.get(level)
    if not repo_raw or not str(repo_raw).strip():
        print(
            f"Error: no repository directory specified for level {level}; "
            f"pass --repo-dir or set BRAIN_REPO_N{level}.",
            file=sys.stderr,
        )
        return 2

    result = rebuild_level(
        level=level,
        repo_dir=Path(str(repo_raw).strip()),
        output_dir=db_dir,
        strict=strict,
        tasks=tasks,
    )
    summary = {"status": "ok", "results": [_result_to_dict(result)]}
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _run_serve(args: argparse.Namespace) -> int:
    has_overrides = any(v is not None for v in (args.db_dir, args.n1, args.n2, args.n3))
    if has_overrides:
        base_cfg = WebhookConfig.from_env()
        repo_dirs = dict(base_cfg.repo_dirs)
        for level, val in ((1, args.n1), (2, args.n2), (3, args.n3)):
            if val is not None and val.strip():
                repo_dirs[level] = Path(val.strip())
        cfg = WebhookConfig(
            webhook_secret=base_cfg.webhook_secret,
            db_dir=Path(args.db_dir) if args.db_dir else base_cfg.db_dir,
            repo_dirs=repo_dirs,
            repo_names=base_cfg.repo_names,
            github_org=base_cfg.github_org,
            git_pull_enabled=base_cfg.git_pull_enabled,
        )
        app = create_app(cfg)
    else:
        app = create_app()

    uvicorn.run(app, host=args.host, port=args.port, log_level=args.log_level.lower())
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Entrypoint for the `brain-indexer` command."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    try:
        if args.command == "rebuild":
            return _run_rebuild(args)
        if args.command == "serve":
            return _run_serve(args)
        parser.print_help(sys.stderr)
        return 2
    except (ValueError, TypeError, OSError, RuntimeError) as exc:
        logger.error("%s", exc)
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
