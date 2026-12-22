"""Single-use magic-link token manager for passwordless Level-1 member sign-in."""

from __future__ import annotations

import secrets
import time

from contacts.crypto import sha256_hex
from contacts.store import ContactRecord, ContactsVault

_INVALID_LINK_MSG = "Invalid, expired, or already used magic link"


class MagicLinkError(Exception):
    """Raised when a magic-link token is invalid, expired, replayed, or orphaned."""


class MagicLinkManager:
    """Issues and atomically consumes single-use SHA-256-hashed magic links."""

    def __init__(
        self,
        vault: ContactsVault,
        ttl_seconds: int = 900,
        cooldown_seconds: int = 0,
        max_active_per_person: int = 5,
    ) -> None:
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be a positive integer.")
        if (
            isinstance(cooldown_seconds, bool)
            or not isinstance(cooldown_seconds, int)
            or cooldown_seconds < 0
        ):
            raise ValueError("cooldown_seconds must be a non-negative integer.")
        if (
            isinstance(max_active_per_person, bool)
            or not isinstance(max_active_per_person, int)
            or max_active_per_person <= 0
        ):
            raise ValueError("max_active_per_person must be a positive integer.")
        self.vault = vault
        self.ttl_seconds = ttl_seconds
        self.cooldown_seconds = cooldown_seconds
        self.max_active_per_person = max_active_per_person

    def issue_for_email(
        self,
        email: str,
        now: int | None = None,
    ) -> tuple[str, ContactRecord] | None:
        """Issue a single-use token for ``email``, or return ``None`` if unavailable.

        Returning ``None`` for unknown, rate-limited, or capped accounts lets callers
        respond with a uniform HTTP 202 to avoid leaking whether an email is registered.
        """
        issued_at = int(time.time()) if now is None else int(now)
        self.vault.prune_magic_links(now=issued_at)

        contact = self.vault.get_by_email(email)
        if contact is None:
            return None

        active_count, latest_issued_at = self.vault.magic_link_stats_for_person(
            contact.person_id,
            now=issued_at,
        )
        if (
            self.cooldown_seconds > 0
            and latest_issued_at is not None
            and issued_at - latest_issued_at < self.cooldown_seconds
        ):
            return None
        if active_count >= self.max_active_per_person:
            return None

        expires_at = issued_at + self.ttl_seconds
        raw_token = secrets.token_urlsafe(32)
        token_sha256 = sha256_hex(raw_token)

        self.vault.store_magic_link(
            token_sha256=token_sha256,
            person_id=contact.person_id,
            issued_at=issued_at,
            expires_at=expires_at,
        )
        return raw_token, contact

    def consume(self, raw_token: str, now: int | None = None) -> ContactRecord:
        """Atomically redeem ``raw_token`` once and return the associated contact."""
        if not isinstance(raw_token, str) or not raw_token:
            raise MagicLinkError(_INVALID_LINK_MSG)

        current_time = int(time.time()) if now is None else int(now)
        token_sha256 = sha256_hex(raw_token)
        person_id = self.vault.consume_magic_link(token_sha256=token_sha256, now=current_time)
        if person_id is None:
            raise MagicLinkError(_INVALID_LINK_MSG)

        contact = self.vault.get_by_person_id(person_id)
        if contact is None:
            raise MagicLinkError(_INVALID_LINK_MSG)
        return contact
