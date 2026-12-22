"""UTF-8 MIME SMTP mailer with Mailpit (unauthenticated) and STARTTLS/TLS support."""

from __future__ import annotations

import os
import smtplib
import ssl
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from email.message import EmailMessage
from typing import Any

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off", ""})


class MailerError(RuntimeError):
    """Raised when SMTP delivery fails; never includes credentials or recipient PII."""


def _parse_bool(raw: str | None, *, default: bool = False, name: str) -> bool:
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if normalized in _TRUE_VALUES:
        return True
    if normalized in _FALSE_VALUES:
        return False
    raise ValueError(f"Invalid boolean value for {name}: expected true/false.")


def _parse_port(raw: str | None, *, default: int = 1025) -> int:
    if raw is None or not raw.strip():
        return default
    try:
        port = int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid SMTP_PORT value {raw!r}; expected integer 1..65535.") from exc
    if not (1 <= port <= 65535):
        raise ValueError(f"SMTP_PORT out of range ({port}); expected 1..65535.")
    return port


def _sanitize_header(value: str, *, field_name: str) -> str:
    """Reject CR/LF characters to prevent SMTP header injection."""
    if "\r" in value or "\n" in value or "\0" in value:
        raise ValueError(f"Header {field_name!r} must not contain CR, LF, or NUL characters.")
    return value.strip()


@dataclass(frozen=True)
class SMTPConfig:
    """SMTP connection and sender configuration (empty host = dry-run noop)."""

    host: str = ""
    port: int = 1025
    username: str = ""
    password: str = field(default="", repr=False)
    use_tls: bool = False
    starttls: bool = False
    sender: str = "brain@asso.local"
    timeout_seconds: float = 10.0

    def __post_init__(self) -> None:
        if not (1 <= self.port <= 65535):
            raise ValueError(f"SMTP port out of range ({self.port}); expected 1..65535.")
        if self.use_tls and self.starttls:
            raise ValueError("Cannot enable both use_tls (implicit TLS) and starttls.")
        if self.timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be strictly positive.")
        _sanitize_header(self.sender, field_name="sender")

    @property
    def enabled(self) -> bool:
        """Return True when an SMTP host is configured; False means dry-run noop."""
        return bool(self.host.strip())

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> SMTPConfig:
        """Build SMTPConfig from environment variables (defaults to disabled/Mailpit port)."""
        source = os.environ if env is None else env
        host = source.get("SMTP_HOST", "").strip()
        port = _parse_port(source.get("SMTP_PORT"), default=1025)
        username = source.get("SMTP_USER", "").strip()
        password = source.get("SMTP_PASS", "")
        use_tls = _parse_bool(source.get("SMTP_TLS"), default=False, name="SMTP_TLS")
        starttls = _parse_bool(source.get("SMTP_STARTTLS"), default=False, name="SMTP_STARTTLS")
        sender = source.get("EMAIL_FROM", "brain@asso.local").strip() or "brain@asso.local"
        return cls(
            host=host,
            port=port,
            username=username,
            password=password,
            use_tls=use_tls,
            starttls=starttls,
            sender=sender,
        )


def _normalize_recipients(to_addrs: Sequence[str]) -> list[str]:
    if isinstance(to_addrs, str):
        raise TypeError("to_addrs must be a sequence of email strings, not a bare str.")
    seen: set[str] = set()
    recipients: list[str] = []
    for raw in to_addrs:
        cleaned = _sanitize_header(raw, field_name="To")
        if not cleaned:
            continue
        key = cleaned.lower()
        if key in seen:
            continue
        seen.add(key)
        recipients.append(cleaned)
    return recipients


def build_email_message(
    *,
    sender: str,
    recipients: Sequence[str],
    subject: str,
    text_body: str,
    html_body: str | None = None,
) -> EmailMessage:
    """Construct a UTF-8 MIME message (plain text + optional HTML alternative)."""
    clean_sender = _sanitize_header(sender, field_name="From")
    clean_subject = _sanitize_header(subject, field_name="Subject")
    clean_recipients = [_sanitize_header(addr, field_name="To") for addr in recipients]

    msg = EmailMessage()
    msg["From"] = clean_sender
    msg["To"] = ", ".join(clean_recipients)
    msg["Subject"] = clean_subject
    msg.set_content(text_body, subtype="plain", charset="utf-8")
    if html_body is not None:
        msg.add_alternative(html_body, subtype="html", charset="utf-8")
    return msg


class Mailer:
    """SMTP email client supporting local unauthenticated Mailpit and TLS/STARTTLS relays."""

    def __init__(self, config: SMTPConfig | None = None) -> None:
        self.config = SMTPConfig.from_env() if config is None else config

    def send_email(
        self,
        to_addrs: Sequence[str],
        subject: str,
        text_body: str,
        html_body: str | None = None,
    ) -> dict[str, Any]:
        """Send a UTF-8 email (or noop in dry-run mode when SMTP_HOST is empty)."""
        recipients = _normalize_recipients(to_addrs)
        clean_subject = _sanitize_header(subject, field_name="Subject")

        if not recipients:
            return {
                "status": "skipped",
                "reason": "no_recipients",
                "recipient_count": 0,
                "subject": clean_subject,
            }

        msg = build_email_message(
            sender=self.config.sender,
            recipients=recipients,
            subject=clean_subject,
            text_body=text_body,
            html_body=html_body,
        )

        if not self.config.enabled:
            return {
                "status": "dry_run",
                "recipient_count": len(recipients),
                "subject": clean_subject,
                "host": "",
                "port": self.config.port,
            }

        host = self.config.host.strip()
        port = self.config.port
        try:
            if self.config.use_tls:
                context = ssl.create_default_context()
                client: smtplib.SMTP = smtplib.SMTP_SSL(
                    host=host,
                    port=port,
                    timeout=self.config.timeout_seconds,
                    context=context,
                )
            else:
                client = smtplib.SMTP(
                    host=host,
                    port=port,
                    timeout=self.config.timeout_seconds,
                )

            with client:
                client.ehlo()
                if self.config.starttls and not self.config.use_tls:
                    context = ssl.create_default_context()
                    client.starttls(context=context)
                    client.ehlo()
                if self.config.username:
                    client.login(self.config.username, self.config.password)
                client.send_message(
                    msg,
                    from_addr=self.config.sender,
                    to_addrs=recipients,
                )
        except (smtplib.SMTPException, OSError, ssl.SSLError) as exc:
            smtp_code = getattr(exc, "smtp_code", None)
            code_suffix = f" code={smtp_code}" if isinstance(smtp_code, int) else ""
            raise MailerError(
                f"SMTP delivery failed ({type(exc).__name__}{code_suffix}) "
                f"via {host}:{port} for {len(recipients)} recipient(s)."
            ) from None

        return {
            "status": "sent",
            "recipient_count": len(recipients),
            "subject": clean_subject,
            "host": host,
            "port": port,
        }
