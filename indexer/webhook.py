"""Starlette ASGI HTTP server receiving GitHub webhooks to trigger atomic level rebuilds."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anyio
import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from indexer.builder import LevelMismatchError, load_tasks_json, rebuild_level
from indexer.github_projects import GitHubProjectsConfig, TaskRecord, fetch_project_tasks

logger = logging.getLogger(__name__)

MAX_WEBHOOK_BYTES: int = 5 * 1024 * 1024

_URL_CREDENTIALS_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/@\s]+@)")

_REPO_LOCKS: dict[int, threading.Lock] = {
    1: threading.Lock(),
    2: threading.Lock(),
    3: threading.Lock(),
}


def _sanitize_error_message(message: str) -> str:
    """Redact any embedded URL credentials (`https://user:pass@...`) before logging."""
    return _URL_CREDENTIALS_RE.sub(r"\1***@", message)


@dataclass(frozen=True, slots=True)
class WebhookConfig:
    """Runtime configuration for the GitHub webhook server."""

    webhook_secret: str
    db_dir: Path
    repo_dirs: dict[int, Path]
    repo_names: dict[int, str]
    github_org: str = ""
    git_pull_enabled: bool = True

    @classmethod
    def from_env(cls) -> WebhookConfig:
        """Read webhook and repository configuration from environment variables."""
        repo_dirs: dict[int, Path] = {}
        for level, env_key in ((1, "BRAIN_REPO_N1"), (2, "BRAIN_REPO_N2"), (3, "BRAIN_REPO_N3")):
            val = os.environ.get(env_key, "").strip()
            if val:
                repo_dirs[level] = Path(val)

        repo_names = {
            1: os.environ.get("REPO_N1_NAME", "brain-n1").strip() or "brain-n1",
            2: os.environ.get("REPO_N2_NAME", "brain-n2").strip() or "brain-n2",
            3: os.environ.get("REPO_N3_NAME", "brain-n3").strip() or "brain-n3",
        }

        db_dir = Path(os.environ.get("BRAIN_DB_DIR", "./data/db").strip() or "./data/db")
        webhook_secret = os.environ.get("GITHUB_WEBHOOK_SECRET", "")
        github_org = os.environ.get("GITHUB_ORG", "").strip()
        git_pull_raw = os.environ.get("BRAIN_GIT_PULL", "1").strip().lower()
        git_pull_enabled = git_pull_raw not in {"0", "false", "no", "off"}

        return cls(
            webhook_secret=webhook_secret,
            db_dir=db_dir,
            repo_dirs=repo_dirs,
            repo_names=repo_names,
            github_org=github_org,
            git_pull_enabled=git_pull_enabled,
        )


def verify_github_signature(secret: str, payload: bytes, signature_header: str | None) -> bool:
    """Verify GitHub `X-Hub-Signature-256` HMAC-SHA256 signature in constant time."""
    if not secret or not signature_header:
        return False
    cleaned = signature_header.strip()
    if not cleaned.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, cleaned)


def _match_repository_level(
    payload: dict[str, Any],
    repo_names: dict[int, str],
    *,
    github_org: str = "",
) -> int | None:
    """Map a GitHub webhook payload's repository to security level 1, 2, or 3."""
    repo_info = payload.get("repository")
    if not isinstance(repo_info, dict):
        return None
    name = str(repo_info.get("name") or "").strip()
    full_name = str(repo_info.get("full_name") or "").strip()

    if github_org:
        expected_prefix = f"{github_org.lower()}/"
        if not full_name.lower().startswith(expected_prefix):
            return None

    for level in (1, 2, 3):
        configured = repo_names.get(level, "")
        if not configured:
            continue
        if configured == name or configured == full_name:
            return level
    return None


def _is_rebuild_trigger(event_type: str, payload: dict[str, Any]) -> tuple[bool, str]:
    """Return `(should_rebuild, reason)` for supported GitHub webhook events."""
    repo_info = payload.get("repository")
    default_branch = "main"
    if isinstance(repo_info, dict):
        raw_default = str(repo_info.get("default_branch") or "").strip()
        if raw_default:
            default_branch = raw_default

    if event_type == "push":
        if payload.get("deleted") is True:
            return False, "branch deleted"
        ref = str(payload.get("ref") or "").strip()
        expected_ref = f"refs/heads/{default_branch}"
        if ref != expected_ref and ref != "refs/heads/main":
            return False, f"push to non-default ref {ref!r}"
        return True, f"push to {ref}"

    if event_type == "pull_request":
        action = str(payload.get("action") or "").strip()
        pr = payload.get("pull_request")
        if action != "closed" or not isinstance(pr, dict) or pr.get("merged") is not True:
            return False, "pull_request not merged"
        base = pr.get("base")
        if isinstance(base, dict):
            base_ref = str(base.get("ref") or "").strip()
            if base_ref and base_ref != default_branch and base_ref != "main":
                return False, f"pull_request merged into non-default branch {base_ref!r}"
        return True, "merged pull_request"

    return False, f"unsupported event {event_type!r}"


def _load_existing_tasks(
    db_path: Path,
    level: int,
    *,
    exclude_ids: set[str] | None = None,
) -> list[TaskRecord]:
    """Preserve previously indexed tasks from `n{level}.db` if GitHub Projects sync fails."""
    if not db_path.is_file():
        return []

    excluded = exclude_ids or set()
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        rows = conn.execute(
            """
            SELECT task_id, projet_id, title, status, assignee, due_date, url, niveau
            FROM tasks
            WHERE niveau = ?
            """,
            (level,),
        ).fetchall()
    except sqlite3.Error as exc:
        logger.warning(
            "Unable to read existing tasks from %s: %s",
            db_path,
            _sanitize_error_message(str(exc)),
        )
        return []
    finally:
        if conn is not None:
            conn.close()

    preserved: list[TaskRecord] = []
    for task_id, projet_id, title, status, assignee, due_date, url, niveau in rows:
        if task_id in excluded:
            continue
        preserved.append(
            TaskRecord(
                task_id=str(task_id),
                projet_id=str(projet_id),
                title=str(title),
                status=str(status),
                assignee=str(assignee) if assignee is not None else None,
                due_date=str(due_date) if due_date is not None else None,
                url=str(url) if url is not None else None,
                niveau=int(niveau),
            )
        )
    return preserved


def _sync_and_rebuild_sync(
    level: int,
    repo_dir: Path,
    db_dir: Path,
    *,
    git_pull_enabled: bool,
) -> dict[str, Any]:
    """Synchronously pull (if git repo) and atomically rebuild `n{level}.db`."""
    lock = _REPO_LOCKS[level]
    with lock:
        if git_pull_enabled and (repo_dir / ".git").exists():
            proc = subprocess.run(
                ["git", "-C", str(repo_dir), "pull", "--ff-only"],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            if proc.returncode != 0:
                detail = _sanitize_error_message(proc.stderr.strip() or proc.stdout.strip())
                raise RuntimeError(f"git pull failed for level {level} ({repo_dir}): {detail}")

        tasks: list[TaskRecord] = []
        if GitHubProjectsConfig.from_env() is not None:
            try:
                tasks = fetch_project_tasks()
            except (httpx.HTTPError, RuntimeError, ValueError) as exc:
                logger.warning(
                    "GitHub Projects task sync failed; preserving existing tasks from n%d.db: %s",
                    level,
                    _sanitize_error_message(str(exc)),
                )
                local_task_ids = {t["task_id"] for t in load_tasks_json(repo_dir, level)}
                tasks = _load_existing_tasks(
                    db_dir / f"n{level}.db",
                    level,
                    exclude_ids=local_task_ids,
                )

        result = rebuild_level(level=level, repo_dir=repo_dir, output_dir=db_dir, tasks=tasks)
        return {
            "status": "rebuilt",
            "level": result.level,
            "db_path": str(result.db_path),
            "entity_count": result.entity_count,
            "edge_count": result.edge_count,
            "task_count": result.task_count,
            "built_at": result.built_at,
        }


class _PayloadTooLargeError(Exception):
    """Raised when an incoming webhook body exceeds MAX_WEBHOOK_BYTES."""


async def _read_bounded_body(request: Request, max_bytes: int) -> bytes:
    """Read request body up to `max_bytes`, failing early before excessive buffering."""
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            declared = int(content_length)
        except ValueError as exc:
            raise ValueError("Invalid Content-Length header") from exc
        if declared > max_bytes:
            raise _PayloadTooLargeError

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            raise _PayloadTooLargeError
        chunks.append(chunk)
    return b"".join(chunks)


def create_app(config: WebhookConfig | None = None) -> Starlette:
    """Build the Starlette ASGI application for `/healthz` and `/webhook/github`."""

    def _resolve_config() -> WebhookConfig:
        return config if config is not None else WebhookConfig.from_env()

    async def healthz(_: Request) -> JSONResponse:
        return JSONResponse({"status": "ok", "service": "brain-indexer"})

    async def github_webhook(request: Request) -> JSONResponse:
        cfg = _resolve_config()

        # Fail closed when webhook secret is missing or empty.
        if not cfg.webhook_secret:
            logger.error("Rejected webhook: GITHUB_WEBHOOK_SECRET is not configured")
            return JSONResponse(
                {"error": "GITHUB_WEBHOOK_SECRET is not configured"},
                status_code=503,
            )

        try:
            body = await _read_bounded_body(request, MAX_WEBHOOK_BYTES)
        except _PayloadTooLargeError:
            return JSONResponse({"error": "Payload too large"}, status_code=413)
        except ValueError:
            return JSONResponse({"error": "Invalid Content-Length header"}, status_code=400)

        signature_header = request.headers.get("x-hub-signature-256")
        if not signature_header:
            return JSONResponse(
                {"error": "Missing X-Hub-Signature-256 header"},
                status_code=401,
            )

        if not verify_github_signature(cfg.webhook_secret, body, signature_header):
            return JSONResponse(
                {"error": "Invalid webhook signature"},
                status_code=403,
            )

        event_type = request.headers.get("x-github-event", "").strip().lower()
        if event_type == "ping":
            return JSONResponse({"status": "pong"})

        try:
            payload = json.loads(body.decode("utf-8")) if body else {}
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return JSONResponse({"error": f"Invalid JSON payload: {exc}"}, status_code=400)

        if not isinstance(payload, dict):
            return JSONResponse({"error": "Webhook payload must be a JSON object"}, status_code=400)

        should_rebuild, reason = _is_rebuild_trigger(event_type, payload)
        if not should_rebuild:
            return JSONResponse({"status": "ignored", "reason": reason})

        level = _match_repository_level(payload, cfg.repo_names, github_org=cfg.github_org)
        if level is None:
            repo_name = (payload.get("repository") or {}).get("name")
            return JSONResponse(
                {
                    "status": "ignored",
                    "reason": "unknown repository",
                    "repository": repo_name,
                }
            )

        repo_dir = cfg.repo_dirs.get(level)
        if repo_dir is None:
            logger.error("Repository directory for level %d is not configured", level)
            return JSONResponse({"error": "Internal rebuild error"}, status_code=500)
        if not repo_dir.is_dir():
            logger.error("Repository directory does not exist for level %d: %s", level, repo_dir)
            return JSONResponse({"error": "Internal rebuild error"}, status_code=500)

        try:
            summary = await anyio.to_thread.run_sync(
                lambda: _sync_and_rebuild_sync(
                    level,
                    repo_dir,
                    cfg.db_dir,
                    git_pull_enabled=cfg.git_pull_enabled,
                )
            )
        except LevelMismatchError as exc:
            logger.error("Level mismatch blocked index rebuild for level %d: %s", level, exc)
            return JSONResponse({"error": str(exc)}, status_code=422)
        except (
            OSError,
            RuntimeError,
            ValueError,
            TypeError,
            sqlite3.Error,
            subprocess.SubprocessError,
        ) as exc:
            logger.error(
                "Failed to process webhook rebuild for level %d: %s",
                level,
                _sanitize_error_message(str(exc)),
            )
            return JSONResponse({"error": "Internal rebuild error"}, status_code=500)

        return JSONResponse(summary, status_code=200)

    routes = [
        Route("/healthz", healthz, methods=["GET"]),
        Route("/webhook/github", github_webhook, methods=["POST"]),
    ]
    return Starlette(routes=routes)


app = create_app()
