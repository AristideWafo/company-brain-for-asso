"""Official Meta WhatsApp Cloud API HTTP client with dry-run mode and PII/secret redaction."""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

MAX_TEXT_LENGTH = 3800
_API_VERSION_RE = re.compile(r"^v\d+\.\d+$")
_DIGITS_ONLY_RE = re.compile(r"^[1-9][0-9]{6,14}$")
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})


class WhatsAppClientError(RuntimeError):
    """Raised when the Meta WhatsApp Cloud API call fails (with secrets/phones redacted)."""


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _parse_bool_env(raw: str | None) -> bool | None:
    if raw is None or not raw.strip():
        return None
    lowered = raw.strip().lower()
    if lowered in _TRUE_VALUES:
        return True
    if lowered in _FALSE_VALUES:
        return False
    raise ValueError(f"Invalid boolean environment value: {raw!r}.")


def _normalize_meta_recipient(to_e164: str) -> tuple[str, str]:
    """Return ``(canonical_e164, digits_only)`` for Meta Graph API ``to`` field."""
    if not isinstance(to_e164, str) or not to_e164.strip():
        raise ValueError("Recipient phone number must be a non-empty string.")
    cleaned = re.sub(r"[\s.\-()]+", "", to_e164.strip())
    digits = cleaned.removeprefix("+")
    if not _DIGITS_ONLY_RE.fullmatch(digits):
        raise ValueError("Recipient phone number must be a valid E.164 phone number.")
    return f"+{digits}", digits


def _truncate_text(body: str, max_chars: int = MAX_TEXT_LENGTH) -> str:
    if len(body) <= max_chars:
        return body
    limit = max_chars - 1
    candidate = body[:limit]
    split_pos = max(candidate.rfind("\n"), candidate.rfind(" "))
    if split_pos > max_chars // 2:
        candidate = candidate[:split_pos]
    return candidate.rstrip() + "…"


def _redact(text: str, *, secrets: Sequence[str]) -> str:
    sanitized = text
    for secret in secrets:
        if secret:
            sanitized = sanitized.replace(secret, "[REDACTED]")
    return sanitized


@dataclass(frozen=True, slots=True)
class WhatsAppClientConfig:
    """Configuration for the official Meta WhatsApp Cloud API client."""

    phone_number_id: str
    access_token: str = field(repr=False)
    api_version: str = "v21.0"
    dry_run: bool = False
    outbox_log: Path | None = None
    api_base_url: str = "https://graph.facebook.com"
    timeout_seconds: float = 15.0

    def __post_init__(self) -> None:
        clean_version = self.api_version.strip()
        if not _API_VERSION_RE.fullmatch(clean_version):
            raise ValueError(
                f"Invalid WhatsApp API version {self.api_version!r}; expected format like 'v21.0'."
            )
        object.__setattr__(self, "api_version", clean_version)
        object.__setattr__(self, "phone_number_id", self.phone_number_id.strip())
        object.__setattr__(self, "access_token", self.access_token.strip())
        object.__setattr__(self, "api_base_url", self.api_base_url.rstrip("/"))
        if not self.dry_run:
            if not self.phone_number_id:
                raise ValueError(
                    "WHATSAPP_PHONE_NUMBER_ID must be non-empty when dry_run is False."
                )
            if not self.access_token:
                raise ValueError(
                    "WHATSAPP_ACCESS_TOKEN must be non-empty when dry_run is False."
                )

    @classmethod
    def from_env(cls) -> WhatsAppClientConfig:
        """Build client configuration from ``WHATSAPP_*`` environment variables."""
        phone_number_id = os.environ.get("WHATSAPP_PHONE_NUMBER_ID", "").strip()
        access_token = os.environ.get("WHATSAPP_ACCESS_TOKEN", "").strip()
        api_version = os.environ.get("WHATSAPP_API_VERSION", "v21.0").strip() or "v21.0"
        api_base_url = (
            os.environ.get("WHATSAPP_API_BASE_URL", "https://graph.facebook.com").strip()
            or "https://graph.facebook.com"
        )
        explicit_dry_run = _parse_bool_env(os.environ.get("WHATSAPP_DRY_RUN"))
        if explicit_dry_run is None:
            dry_run = not (phone_number_id and access_token)
        else:
            dry_run = explicit_dry_run

        raw_outbox = os.environ.get("WHATSAPP_OUTBOX_LOG", "").strip()
        outbox_log = Path(raw_outbox) if raw_outbox else None
        return cls(
            phone_number_id=phone_number_id,
            access_token=access_token,
            api_version=api_version,
            dry_run=dry_run,
            outbox_log=outbox_log,
            api_base_url=api_base_url,
        )


class WhatsAppCloudClient:
    """Thin client for Meta WhatsApp Cloud API ``POST /{api_version}/{phone_number_id}/messages``."""

    def __init__(
        self,
        config: WhatsAppClientConfig,
        *,
        transport: httpx.BaseTransport | None = None,
        on_dry_run_send: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.config = config
        self._transport = transport
        self._on_dry_run_send = on_dry_run_send
        self._lock = threading.Lock()
        self.outbox: list[dict[str, Any]] = []

    def _messages_url(self) -> str:
        return (
            f"{self.config.api_base_url}/{self.config.api_version}/"
            f"{self.config.phone_number_id}/messages"
        )

    def _append_outbox_log(self, receipt: dict[str, Any]) -> None:
        if self.config.outbox_log is None:
            return
        log_path = self.config.outbox_log
        log_path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(receipt, ensure_ascii=False, separators=(",", ":")) + "\n"
        fd = os.open(log_path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
        try:
            os.write(fd, line.encode("utf-8"))
        finally:
            os.close(fd)

    def _record_dry_run(
        self,
        *,
        receipt: dict[str, Any],
        inspect_entry: dict[str, Any],
    ) -> dict[str, Any]:
        with self._lock:
            self.outbox.append(inspect_entry)
            self._append_outbox_log(receipt)
        if self._on_dry_run_send is not None:
            self._on_dry_run_send(dict(inspect_entry))
        return {"messaging_product": "whatsapp", "messages": [{"id": receipt["message_id"]}]}

    def _post_payload(
        self,
        payload: dict[str, Any],
        *,
        canonical_e164: str,
        digits_only: str,
    ) -> dict[str, Any]:
        redaction_targets = (
            self.config.access_token,
            canonical_e164,
            digits_only,
        )
        headers = {
            "Authorization": f"Bearer {self.config.access_token}",
            "Content-Type": "application/json",
        }
        try:
            with httpx.Client(
                timeout=self.config.timeout_seconds,
                transport=self._transport,
            ) as client:
                response = client.post(
                    self._messages_url(),
                    json=payload,
                    headers=headers,
                )
        except httpx.HTTPError as exc:
            detail = _redact(str(exc), secrets=redaction_targets)
            raise WhatsAppClientError(f"WhatsApp Cloud API request failed: {detail}") from None

        if not response.is_success:
            detail = ""
            try:
                err_json = response.json()
                if isinstance(err_json, dict):
                    err_obj = err_json.get("error")
                    if isinstance(err_obj, dict) and isinstance(err_obj.get("message"), str):
                        detail = f": {err_obj['message'][:240]}"
                    elif isinstance(err_json.get("message"), str):
                        detail = f": {err_json['message'][:240]}"
            except ValueError:
                if response.text:
                    detail = f": {response.text[:240]}"
            safe_detail = _redact(detail, secrets=redaction_targets)
            raise WhatsAppClientError(
                f"WhatsApp Cloud API error (HTTP {response.status_code}){safe_detail}"
            )

        try:
            data = response.json()
        except ValueError as exc:
            raise WhatsAppClientError("WhatsApp Cloud API returned invalid JSON.") from exc
        if not isinstance(data, dict):
            raise WhatsAppClientError("WhatsApp Cloud API returned unexpected response payload.")
        return data

    def send_text_reply(
        self,
        to_e164: str,
        body: str,
        reply_to_msg_id: str | None = None,
    ) -> dict[str, Any]:
        """Send a 1-to-1 text reply truncated to <= 3800 characters."""
        canonical_e164, digits_only = _normalize_meta_recipient(to_e164)
        truncated = _truncate_text(body or "", MAX_TEXT_LENGTH)
        recipient_digest = _sha256_hex(canonical_e164)

        if self.config.dry_run:
            message_id = f"wamid.dryrun.{uuid.uuid4().hex[:16]}"
            receipt: dict[str, Any] = {
                "timestamp": _utc_now_iso(),
                "kind": "text",
                "recipient_sha256": recipient_digest,
                "body_preview_len": len(truncated),
                "message_id": message_id,
            }
            inspect_entry: dict[str, Any] = {
                **receipt,
                "body": truncated,
                "reply_to_msg_id": reply_to_msg_id,
            }
            return self._record_dry_run(receipt=receipt, inspect_entry=inspect_entry)

        payload: dict[str, Any] = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": digits_only,
            "type": "text",
            "text": {
                "preview_url": False,
                "body": truncated,
            },
        }
        if reply_to_msg_id and reply_to_msg_id.strip():
            payload["context"] = {"message_id": reply_to_msg_id.strip()}

        return self._post_payload(
            payload,
            canonical_e164=canonical_e164,
            digits_only=digits_only,
        )

    def send_utility_template(
        self,
        to_e164: str,
        template_name: str,
        language_code: str,
        body_parameters: list[str],
    ) -> dict[str, Any]:
        """Send an approved Meta ``utility`` template message to an individual recipient."""
        canonical_e164, digits_only = _normalize_meta_recipient(to_e164)
        clean_name = template_name.strip()
        clean_lang = language_code.strip()
        if not clean_name:
            raise ValueError("template_name must be non-empty.")
        if not clean_lang:
            raise ValueError("language_code must be non-empty.")

        params = [str(param) for param in body_parameters]
        recipient_digest = _sha256_hex(canonical_e164)

        if self.config.dry_run:
            message_id = f"wamid.dryrun.{uuid.uuid4().hex[:16]}"
            receipt: dict[str, Any] = {
                "timestamp": _utc_now_iso(),
                "kind": "utility_template",
                "recipient_sha256": recipient_digest,
                "template_name": clean_name,
                "language_code": clean_lang,
                "parameter_count": len(params),
                "message_id": message_id,
            }
            inspect_entry: dict[str, Any] = {
                **receipt,
                "body_parameters": params,
            }
            return self._record_dry_run(receipt=receipt, inspect_entry=inspect_entry)

        payload: dict[str, Any] = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": digits_only,
            "type": "template",
            "template": {
                "name": clean_name,
                "language": {"code": clean_lang},
                "components": [
                    {
                        "type": "body",
                        "parameters": [{"type": "text", "text": p} for p in params],
                    }
                ],
            },
        }
        return self._post_payload(
            payload,
            canonical_e164=canonical_e164,
            digits_only=digits_only,
        )
