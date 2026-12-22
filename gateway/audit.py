"""Structured JSONL audit logger for every MCP read operation."""

from __future__ import annotations

import json
import os
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

AuditStatus = Literal["ok", "not_found", "error"]


def resolve_audit_log_path(db_dir: Path | str, audit_log: Path | str | None = None) -> Path:
    """Resolve the audit JSONL path from explicit argument, BRAIN_AUDIT_LOG, or db_dir."""
    if audit_log is not None:
        return Path(audit_log)
    env_path = os.environ.get("BRAIN_AUDIT_LOG", "").strip()
    if env_path:
        return Path(env_path)
    return Path(db_dir) / "audit.jsonl"


class AuditLogger:
    """Thread-safe append-only JSONL audit logger (never logs credentials or secrets)."""

    def __init__(self, log_path: Path | str) -> None:
        self.log_path = Path(log_path)
        self._lock = threading.Lock()

    def log_access(
        self,
        *,
        user: str,
        level: int,
        action: str,
        target: str,
        status: AuditStatus,
    ) -> dict[str, object]:
        """Append a structured audit entry and flush it to disk."""
        safe_target = target if len(target) <= 500 else target[:497] + "..."
        record: dict[str, object] = {
            "timestamp": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "user": str(user),
            "level": int(level),
            "action": str(action),
            "target": safe_target,
            "status": status,
        }
        line_bytes = (
            json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        ).encode("utf-8")
        with self._lock:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(
                self.log_path,
                os.O_WRONLY | os.O_CREAT | os.O_APPEND,
                0o600,
            )
            try:
                os.write(fd, line_bytes)
            finally:
                os.close(fd)
        return record
