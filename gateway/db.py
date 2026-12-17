"""Physical read-only SQLite isolation per security level (n1.db .. n{user_level}.db)."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from types import TracebackType
from typing import Self

VALID_LEVELS: tuple[int, ...] = (1, 2, 3)


def validate_user_level(user_level: int) -> int:
    """Validate that user_level is strictly an integer in (1, 2, 3)."""
    if isinstance(user_level, bool) or not isinstance(user_level, int) or user_level not in VALID_LEVELS:
        raise PermissionError(f"Invalid access level {user_level!r}; expected 1, 2, or 3.")
    return user_level


def _readonly_sqlite_uri(path: Path) -> str:
    """Build a percent-encoded SQLite read-only file URI."""
    return f"{path.resolve().as_uri()}?mode=ro"


class LevelDBPool:
    """Read-only SQLite connection pool strictly bounded to levels ``1..user_level``.

    Database files above ``user_level`` are never opened, stat'ed, or touched.
    """

    def __init__(self, db_dir: Path | str, user_level: int) -> None:
        self.db_dir = Path(db_dir)
        self.user_level = validate_user_level(user_level)
        self._connections: dict[int, sqlite3.Connection] = {}
        self._open_authorized_dbs()

    def _open_authorized_dbs(self) -> None:
        try:
            for level in range(1, self.user_level + 1):
                db_path = self.db_dir / f"n{level}.db"
                if not os.path.lexists(db_path):
                    if level == 1:
                        raise FileNotFoundError(f"Required level database not found: {db_path}")
                    continue
                conn = sqlite3.connect(_readonly_sqlite_uri(db_path), uri=True, check_same_thread=True)
                try:
                    conn.row_factory = sqlite3.Row
                    conn.execute("PRAGMA query_only = ON;")
                    # Validate readable SQLite header immediately so corrupt/unreadable DBs fail closed.
                    conn.execute("SELECT 1 FROM sqlite_master LIMIT 1;").fetchone()
                except Exception:
                    conn.close()
                    raise
                self._connections[level] = conn
        except Exception:
            self.close()
            raise

    @property
    def levels(self) -> tuple[int, ...]:
        """Return opened authorized levels in ascending order."""
        return tuple(sorted(self._connections))

    def items(self) -> Iterator[tuple[int, sqlite3.Connection]]:
        """Yield ``(level, connection)`` pairs in ascending order (1 -> user_level)."""
        for level in self.levels:
            yield level, self._connections[level]

    def connections(self) -> Iterator[sqlite3.Connection]:
        """Yield opened SQLite connections in ascending level order."""
        for level in self.levels:
            yield self._connections[level]

    def get(self, level: int) -> sqlite3.Connection | None:
        """Return connection for an authorized level, or None if not present."""
        return self._connections.get(level)

    def close(self) -> None:
        """Close all open SQLite connections."""
        for conn in self._connections.values():
            try:
                conn.close()
            except sqlite3.Error:
                pass
        self._connections.clear()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()
